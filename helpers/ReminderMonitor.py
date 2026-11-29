"""Avisos de salud de los recordatorios (F1.13): al final de cada barrido, mira unos pocos contadores baratos y deja un `ERROR` (o
`WARNING`) en el log cuando algo va mal. Los errores de cada envío ya van al log por fila y con su uuid (`ReminderSender`); esto es el
resumen que se puede vigilar con un solo `grep "Reminder alert"`.

Avisos (cada uno con su código, que va en el mensaje como `Reminder alert [codigo]: ...`):

- `retrying` (ERROR): hay más de `REMINDER_ALERT_RETRYING` recordatorios con algún intento fallido (proveedores SMTP caídos, sin cuota...).
- `abandoned` (ERROR): algún recordatorio ha agotado sus intentos desde el barrido anterior (se mira hasta dos intervalos atrás: cada
  abandono avisa una o dos veces, no cada cinco minutos durante un día).
- `sending_expired` (ERROR): quedan filas `sending` con el claim caducado después del rescate que hace el propio barrido.
- `recovered` (WARNING): el barrido rescató claims caducados: un worker murió a mitad de un envío (posible duplicado, ver `ReminderSender`).
- `overdue` (ERROR): hay recordatorios que ya tocaban hace más de `REMINDER_ALERT_OVERDUE_MINUTES` minutos y siguen sin enviarse (worker
  atascado o cola retrasada). Solo cuenta los locales activados y que **no** estén en su franja de silencio ni acaben de salir de ella
  (los recordatorios que vencieron durante el silencio salen al terminar la franja: no es un retraso).

Alcance: solo los locales activados; las filas `pending` de un local apagado se quedan quietas a propósito y no deben avisar.

Límite: el barrido corre en el worker de recordatorios, así que si ese worker está **parado** no hay barrido ni aviso; eso se vigila desde
fuera (`scripts/smoke_test.sh --reminder-worker`, el healthcheck del contenedor y `scripts/reminder_review.py`, ver `docs/reminders.md`).
`/health` no lo incluye a propósito: un fallo de recordatorios no debe degradar la API de las reservas.
"""
import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import pytz
from sqlalchemy import func

import globals as app_globals
from db import db
from helpers import ReminderConfig as cfg
from helpers import ReminderController as rc
from models.booking import BookingModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_ABANDONED, REMINDER_PENDING, REMINDER_SENDING

ALERT_RETRYING = 'retrying'
ALERT_ABANDONED = 'abandoned'
ALERT_SENDING_EXPIRED = 'sending_expired'
ALERT_RECOVERED = 'recovered'
ALERT_OVERDUE = 'overdue'


@dataclass
class MonitorReport:
    """Contadores de la comprobación y los avisos que han saltado (`alerts`: códigos)."""
    retrying: int = 0
    abandoned_recent: int = 0
    sending_expired: int = 0
    recovered: int = 0
    overdue: int = 0
    alerts: List[str] = field(default_factory=list)


def last_quiet_end(now_aware: datetime.datetime, settings) -> Optional[datetime.datetime]:
    """Último instante `<= now` en que terminó la franja de silencio del local, o `None` si no tiene franja."""
    if settings.quiet_start is None or settings.quiet_end is None:
        return None
    local = now_aware.astimezone(pytz.timezone(settings.location))
    end = rc._wall(local.date(), settings.quiet_end, settings.location)
    if end > now_aware:
        end = rc._wall(local.date() - datetime.timedelta(days=1), settings.quiet_end, settings.location)
    return end


def _overdue_workers(active: Dict[str, object], now: datetime.datetime, minutes: int) -> List[int]:
    """`worker_id` de los locales donde un recordatorio retrasado es un retraso de verdad (activos, fuera del silencio y de su cola de salida)."""
    now_aware = pytz.utc.localize(now)
    grace = datetime.timedelta(minutes=minutes)
    workers = []
    for local_id, settings in active.items():
        if not rc.can_send_now(now_aware, settings):
            continue
        ended = last_quiet_end(now_aware, settings)
        if ended is not None and now_aware < ended + grace:
            continue  # acaba de terminar el silencio: lo que venció durante él está saliendo ahora
        workers.extend(cfg.local_worker_ids(local_id))
    return workers


def _count(query) -> int:
    return int(query.scalar() or 0)


def check(now: datetime.datetime, active: Dict[str, object], recovered: int = 0, _uuid=None) -> MonitorReport:
    """Calcula los contadores y registra los avisos. `now` es UTC naive; `active` = locales activados con sus ajustes."""
    report = MonitorReport(recovered=recovered)
    interval = datetime.timedelta(minutes=max(1, int(app_globals.REMINDER_SWEEP_MINUTES)))
    workers = [w for local_id in active for w in cfg.local_worker_ids(local_id)]
    if not workers:
        return report
    scoped = (db.session.query(func.count(ReminderModel.id))
              .join(BookingModel, BookingModel.id == ReminderModel.booking_id).filter(BookingModel.worker_id.in_(workers)))

    report.retrying = _count(scoped.filter(ReminderModel.status == REMINDER_PENDING, ReminderModel.attempts > 0))
    report.sending_expired = _count(scoped.filter(ReminderModel.status == REMINDER_SENDING, ReminderModel.next_attempt_at <= now))
    report.abandoned_recent = _count(scoped.filter(ReminderModel.status == REMINDER_ABANDONED,
                                                   ReminderModel.datetime_updated >= now - 2 * interval))
    overdue_workers = _overdue_workers(active, now, max(0, int(app_globals.REMINDER_ALERT_OVERDUE_MINUTES)))
    if overdue_workers:
        cutoff = now - datetime.timedelta(minutes=max(0, int(app_globals.REMINDER_ALERT_OVERDUE_MINUTES)))
        report.overdue = _count(db.session.query(func.count(ReminderModel.id))
                                .join(BookingModel, BookingModel.id == ReminderModel.booking_id)
                                .filter(BookingModel.worker_id.in_(overdue_workers), ReminderModel.status == REMINDER_PENDING,
                                        ReminderModel.next_attempt_at <= cutoff))

    threshold = max(0, int(app_globals.REMINDER_ALERT_RETRYING))
    problems = (
        (report.retrying > threshold, ALERT_RETRYING, 'ERROR',
         f'{report.retrying} reminders have failed attempts (threshold {threshold}): SMTP providers down or out of quota?'),
        (report.abandoned_recent > 0, ALERT_ABANDONED, 'ERROR',
         f'{report.abandoned_recent} reminders ran out of attempts and were abandoned since the previous sweep'),
        (report.sending_expired > 0, ALERT_SENDING_EXPIRED, 'ERROR',
         f'{report.sending_expired} reminders are still "sending" with an expired claim after the recovery'),
        (report.recovered > 0, ALERT_RECOVERED, 'WARNING',
         f'{report.recovered} expired claims were recovered: a reminders worker died in the middle of a send (a duplicate is possible)'),
        (report.overdue > 0, ALERT_OVERDUE, 'ERROR',
         f'{report.overdue} reminders have been due for more than {app_globals.REMINDER_ALERT_OVERDUE_MINUTES} minutes and were not sent '
         f'(reminders worker stuck or queue delayed)'))
    for raised, code, level, message in problems:
        if raised:
            report.alerts.append(code)
            app_globals.log(f'Reminder alert [{code}]: {message}.', uuid=_uuid, level=level)
    return report
