"""Barrido de recordatorios (F1.8): localiza las reservas que merecen un recordatorio, crea su fila `reminder` y encola el envío.

Lo ejecuta `reminder_sweep` (cola `reminders`) cada `REMINDER_SWEEP_MINUTES` desde beat. La MariaDB es compartida con la reserva
en tiempo real, así que el barrido está pensado para no estorbar: consultas acotadas, de la más barata a la más cara, por lotes,
con pausas, con un tope de tiempo y con un tope por consulta (`max_statement_time`). La corrección **no** depende del lock ni de
Redis: la BD decide (UNIQUE `(booking_id, appointment_start)` y claim atómico de F1.6), así que cien barridos a la vez, o los dos
servidores, dejan una fila y un correo.

Orden de una pasada:

1. **Interruptor de sistema** (memoria): apagado = termina sin una sola consulta ni escritura.
2. Lock corto en Redis contra solapes (si Redis falla se sigue: es una optimización).
3. Mantenimiento: rescata las filas `sending` cuyo claim caducó (F1.6).
4. **Candidatas**, una consulta por local activo y lote: reserva confirmada, de los workers del local (los `worker_id` salen de la
   caché de ajustes), con la cita en la ventana, con consentimiento aceptado y **sin** fila `reminder` para esa hora de cita
   (anti-join). Paginación por clave (`id > último`), sin `FOR UPDATE`, un commit por lote.
5. Por lote y **sin N+1** (una consulta `IN` por cosa): cliente por el teléfono **actual** (no por `booking.client_id`, que puede
   estar desfasado), su última decisión de consentimiento, inscripción al rollout y bloqueos del email y del teléfono.
6. Reglas de F1.1 (`eligibility_reason`, canal efectivo, hora de vencimiento) y `INSERT` de la fila con `next_attempt_at` = vencimiento.
7. **Encolado**: las filas `pending` que ya vencen (nuevas o reintentos con espera lineal) de los locales que no están en franja de
   silencio. Una marca en Redis evita reencolar la misma fila en cada pasada mientras la cola va retrasada; si falla Redis se encola igual.

Todo instante es UTC naive; las horas de la reserva son hora local del local. El envío (claim, revalidación, SMTP) es de F1.7.
"""
import contextlib
import datetime
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

import pytz
from sqlalchemy import and_, event
from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import db
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from helpers import ReminderMonitor as monitor
from helpers import ReminderController as rc
from helpers.ReminderSender import utc_to_local_naive
from helpers.Database import delete_key_value_cache, set_key_if_absent
from helpers.PhoneHelper import normalize_phone
from helpers.ReminderConsentController import normalize_email
from models.blocked_email import BlockedEmailModel
from helpers.ExcludedPhones import excluded_among
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_PENDING
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.status import StatusModel

SWEEP_TASK = 'celery_app.tasks.reminder_sweep'
LOCK_KEY = 'reminder_sweep_lock'
ENQUEUED_KEY = 'reminder_enqueued_%s'


@dataclass
class SweepStats:
    """Contadores de una pasada (van al log y los tests los comprueban)."""
    off: bool = False  # sistema apagado: no se hizo nada
    locked: bool = False  # otro barrido tenía el lock
    truncated: bool = False  # se cortó por `REMINDER_SWEEP_MAX_SECONDS`
    locals: int = 0
    scanned: int = 0  # candidatas leídas
    created: int = 0  # filas `reminder` nuevas
    enqueued: int = 0  # tareas de envío encoladas
    recovered: int = 0  # claims caducados rescatados
    errors: int = 0
    retrying: int = 0  # `pending` con algún intento fallido (ver `ReminderMonitor`)
    overdue: int = 0  # ya tocaban hace más de REMINDER_ALERT_OVERDUE_MINUTES y no han salido
    sending_expired: int = 0  # `sending` con el claim caducado tras el rescate
    abandoned_recent: int = 0  # abandonados desde el barrido anterior
    alerts: list = field(default_factory=list)  # códigos de los avisos que han saltado en esta pasada
    queries: int = 0
    seconds: float = 0.0
    skipped: Counter = field(default_factory=Counter)  # por motivo de `eligibility_reason` u otro

    def summary(self) -> str:
        return (f"off={self.off} locked={self.locked} truncated={self.truncated} locals={self.locals} scanned={self.scanned} "
                f"created={self.created} enqueued={self.enqueued} recovered={self.recovered} errors={self.errors} "
                f"retrying={self.retrying} overdue={self.overdue} sending_expired={self.sending_expired} abandoned={self.abandoned_recent} "
                f"alerts={self.alerts} skipped={dict(self.skipped)} queries={self.queries} seconds={self.seconds:.2f}")


# Se sustituyen en los tests.
_clock = time.monotonic
_sleep = time.sleep


def _batch() -> int:
    return max(1, int(app_globals.REMINDER_SWEEP_BATCH))


def sweep_interval_seconds() -> int:
    return max(1, int(app_globals.REMINDER_SWEEP_MINUTES)) * 60


def beat_schedule() -> dict:
    """Entrada de beat del barrido. Con el sistema apagado no se programa (ni siquiera se encola la tarea)."""
    if not cfg.system_enabled():
        return {}
    return {'reminder-sweep': {'task': SWEEP_TASK, 'schedule': float(sweep_interval_seconds()),
                               'options': {'queue': app_globals.REMINDER_QUEUE}}}


# --------------------------------------------------------------------------------------------------------------------
# Sesión acotada (solo MariaDB/MySQL): READ COMMITTED y tope por consulta
# --------------------------------------------------------------------------------------------------------------------

def _is_mysql() -> bool:
    return db.engine.dialect.name in ('mysql', 'mariadb')


@contextlib.contextmanager
def _guarded():
    """Una transacción corta del barrido. En MariaDB: `READ COMMITTED` (sin bloqueos de huecos sobre `booking`) y
    `max_statement_time` (una consulta lenta se aborta en vez de ocupar la BD compartida). Al salir restaura el tope de la conexión
    y confirma. Si algo falla, revierte y relanza."""
    if not _is_mysql():
        try:
            yield db.session
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return
    db.session.commit()  # el nivel de aislamiento solo se puede fijar al empezar una transacción
    timeout = max(0, int(app_globals.REMINDER_DB_STATEMENT_TIMEOUT_S))
    conn = db.session.connection(execution_options={'isolation_level': 'READ COMMITTED'})
    try:
        if timeout:
            conn.exec_driver_sql(f'SET SESSION max_statement_time = {timeout}')
        try:
            yield db.session
        finally:  # también si la consulta se abortó por el tope: la conexión vuelve al pool sin él
            if timeout:
                try:
                    conn.exec_driver_sql('SET SESSION max_statement_time = DEFAULT')
                except Exception:
                    pass
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


@contextlib.contextmanager
def _count_queries(stats: SweepStats):
    def counter(*_args):
        stats.queries += 1

    event.listen(db.engine, 'before_cursor_execute', counter)
    try:
        yield
    finally:
        event.remove(db.engine, 'before_cursor_execute', counter)


# --------------------------------------------------------------------------------------------------------------------
# Candidatas
# --------------------------------------------------------------------------------------------------------------------

def _quiet_span(settings) -> datetime.timedelta:
    """Duración de la franja de silencio: la hora de envío puede adelantarse hasta tanto."""
    if settings.quiet_start is None or settings.quiet_end is None:
        return datetime.timedelta(0)
    start = datetime.timedelta(hours=settings.quiet_start.hour, minutes=settings.quiet_start.minute)
    end = datetime.timedelta(hours=settings.quiet_end.hour, minutes=settings.quiet_end.minute)
    return (end - start) % datetime.timedelta(days=1)


def _candidates(session, local_id, settings, workers, confirmed_id, now_local, after_id):
    """Siguiente lote de reservas candidatas del local (acotado en SQL, con anti-join contra `reminder`)."""
    lower = now_local + datetime.timedelta(minutes=settings.min_minutes)
    upper = now_local + datetime.timedelta(hours=settings.hours_before) + _quiet_span(settings)
    return (session.query(BookingModel.id, BookingModel.datetime_init, BookingModel.datetime_created,
                          BookingModel.client_tlf, BookingModel.client_email)
            .join(ReminderConsentModel, ReminderConsentModel.booking_id == BookingModel.id)
            # anti-join con LEFT JOIN: una búsqueda por la UNIQUE por candidata (un NOT EXISTS lo materializa leyendo toda `reminder`)
            .outerjoin(ReminderModel, and_(ReminderModel.booking_id == BookingModel.id,
                                           ReminderModel.appointment_start == BookingModel.datetime_init))
            .filter(BookingModel.status_id == confirmed_id, BookingModel.worker_id.in_(workers),
                    BookingModel.datetime_init >= lower, BookingModel.datetime_init <= upper,
                    ReminderConsentModel.accepted.is_(True), BookingModel.id > after_id, ReminderModel.id.is_(None))
            .order_by(BookingModel.id).limit(_batch()).all())


def _client_preferences(session, client_ids):
    """`{client_id: (accepted, texto)}`: la decisión más reciente de cada cliente, en una sola consulta."""
    latest = {}
    for client_id, accepted, text, created, consent_id in (
            session.query(BookingModel.client_id, ReminderConsentModel.accepted, ReminderConsentModel.consent_text,
                          BookingModel.datetime_created, ReminderConsentModel.id)
            .join(BookingModel, BookingModel.id == ReminderConsentModel.booking_id)
            .filter(BookingModel.client_id.in_(client_ids))):
        key = (created or datetime.datetime.min, consent_id)
        if client_id not in latest or key > latest[client_id][0]:
            latest[client_id] = (key, (bool(accepted), text))
    return {client_id: value for client_id, (_key, value) in latest.items()}


def _lookups(session, local_id, settings, rows):
    """Cliente, preferencia, inscripción y bloqueos de todo el lote: una consulta `IN` por cosa (sin N+1)."""
    phones = {normalize_phone(r.client_tlf) for r in rows} - {None, ''}
    emails = {normalize_email(r.client_email) for r in rows} - {None, ''}
    clients = {}
    if phones:
        clients = {phone: cid for cid, phone in session.query(ClientModel.id, ClientModel.phone_norm)
                   .filter(ClientModel.local_id == local_id, ClientModel.phone_norm.in_(phones))}
    client_ids = set(clients.values())
    prefs = _client_preferences(session, client_ids) if client_ids else {}
    enrolled = {}
    if client_ids and settings.rollout_mode != rc.ROLLOUT_ALL:
        for cid, channel in session.query(ReminderEnrollmentModel.client_id, ReminderEnrollmentModel.channel) \
                .filter(ReminderEnrollmentModel.client_id.in_(client_ids)):
            enrolled.setdefault(cid, set()).add(channel)
    blocked_emails = {e for (e,) in session.query(BlockedEmailModel.email_norm)
                      .filter(BlockedEmailModel.local_id == local_id, BlockedEmailModel.email_norm.in_(emails))} if emails else set()
    blocked_phones = {p for (p,) in session.query(BlockedPhoneModel.phone_norm)
                      .filter(BlockedPhoneModel.local_id == local_id, BlockedPhoneModel.phone_norm.in_(phones))} if phones else set()
    excluded = excluded_among(local_id, phones, session)  # teléfonos que no identifican a un cliente (#177)
    return clients, prefs, enrolled, blocked_emails, blocked_phones, excluded


def _decide(rows, lookups, settings, now_aware):
    """`[(booking_id, datetime_init, canal, vencimiento_utc)]` de las que merecen fila, y el motivo de las demás."""
    clients, prefs, enrolled, blocked_emails, blocked_phones, excluded = lookups
    to_create, skipped = [], Counter()
    for r in rows:
        phone, email = normalize_phone(r.client_tlf) or None, normalize_email(r.client_email) or None
        client_id = clients.get(phone)
        accepted, text = prefs.get(client_id, (None, None))
        booking = rc.BookingInfo(status=app_globals.CONFIRMED_STATUS, datetime_init=r.datetime_init,
                                 datetime_created=rc.booking_created_local(r.datetime_created, r.datetime_init, settings.location),
                                 opt_in=True,
                                 email=email, phone=phone)
        client = rc.ClientInfo(opt_in=accepted, opt_in_text=text, email_blocked=email in blocked_emails,
                               phone_blocked=phone in blocked_phones, excluded=phone in excluded)
        channels = enrolled.get(client_id, ())
        reason = rc.eligibility_reason(booking, client, settings, now_aware, True, channels)
        if reason:
            skipped[reason] += 1
            continue
        channel = rc.resolve_channel(settings, booking, client, channels)
        if channel != rc.CHANNEL_EMAIL:  # el canal de WhatsApp es de la fase 2
            skipped['unsupported_channel'] += 1
            continue
        if rc.is_too_late(r.datetime_init, now_aware, settings):
            skipped[rc.SKIP_TOO_LATE] += 1
            continue
        due = rc.compute_due_at(r.datetime_init, booking.datetime_created, settings)
        to_create.append((r.id, r.datetime_init, channel, due.astimezone(pytz.utc).replace(tzinfo=None)))
    return to_create, skipped


def _add_all(session, to_create, now):
    """Un solo `INSERT` (executemany) con todo el lote."""
    session.execute(ReminderModel.__table__.insert(), [
        dict(booking_id=booking_id, appointment_start=start, channel=channel, status=REMINDER_PENDING, attempts=0,
             next_attempt_at=due, datetime_created=now, datetime_updated=now)
        for booking_id, start, channel, due in to_create])


def _time_left(deadline) -> bool:
    return _clock() < deadline


def _pause():
    pause = max(0, int(app_globals.REMINDER_SWEEP_PAUSE_MS)) / 1000
    if pause:
        _sleep(pause)


def _discover(local_id, settings, workers, confirmed_id, now, deadline, stats):
    now_aware = pytz.utc.localize(now)
    now_local = utc_to_local_naive(now, settings.location)
    after_id = 0
    while True:
        if not _time_left(deadline):
            stats.truncated = True
            return
        to_create = []
        try:
            with _guarded() as session:
                rows = _candidates(session, local_id, settings, workers, confirmed_id, now_local, after_id)
                if not rows:
                    return
                to_create, skipped = _decide(rows, _lookups(session, local_id, settings, rows), settings, now_aware)
                _add_all(session, to_create, now)  # el INSERT del lote se confirma al salir
            created = len(to_create)
        except IntegrityError:  # otro barrido se adelantó (UNIQUE): una a una, contando solo las propias
            created = sum(1 for item in to_create if rcl.create_reminder(*item, now=now) is not None)
        stats.created += created
        stats.scanned += len(rows)
        stats.skipped.update(skipped)
        after_id = rows[-1].id
        if len(rows) < _batch():
            return
        _pause()


# --------------------------------------------------------------------------------------------------------------------
# Encolado
# --------------------------------------------------------------------------------------------------------------------

def _mark_enqueued(reminder_id) -> bool:
    """False si ya se encoló hace poco (la cola va retrasada). Si Redis falla, se encola igual: el claim evita el duplicado."""
    try:
        return set_key_if_absent(ENQUEUED_KEY % reminder_id, 1, exp=2 * sweep_interval_seconds())
    except Exception:
        return True


def _enqueue_due(active, now, enqueue, deadline, stats):
    now_aware = pytz.utc.localize(now)
    worker_ids = [w for local_id, s in active.items() if rc.can_send_now(now_aware, s) for w in cfg.local_worker_ids(local_id)]
    if not worker_ids:
        return
    after_id = 0
    while True:
        if not _time_left(deadline):
            stats.truncated = True
            return
        with _guarded() as session:
            ids = [i for (i,) in session.query(ReminderModel.id)
                   .join(BookingModel, BookingModel.id == ReminderModel.booking_id)
                   .filter(ReminderModel.status == REMINDER_PENDING, ReminderModel.next_attempt_at <= now,
                           ReminderModel.channel == rc.CHANNEL_EMAIL, BookingModel.worker_id.in_(worker_ids),
                           ReminderModel.id > after_id)
                   .order_by(ReminderModel.id).limit(_batch()).all()]
        for reminder_id in ids:
            if _mark_enqueued(reminder_id):
                enqueue(reminder_id)
                stats.enqueued += 1
        if len(ids) < _batch():
            return
        after_id = ids[-1]
        _pause()


# --------------------------------------------------------------------------------------------------------------------
# Pasada completa
# --------------------------------------------------------------------------------------------------------------------

def _acquire_lock(ttl) -> Optional[bool]:
    """True si se obtuvo, False si lo tiene otro barrido, `None` si Redis no responde (se sigue sin lock)."""
    try:
        return bool(set_key_if_absent(LOCK_KEY, 1, exp=ttl))
    except Exception as e:
        app_globals.log('Reminder sweep: the lock could not be taken (Redis); continuing without it.', level='WARNING', error=e)
        return None


def sweep(enqueue: Callable[[int], None], now: Optional[datetime.datetime] = None, _uuid=None) -> SweepStats:
    """Una pasada del barrido. `enqueue(reminder_id)` encola el envío (la tarea de Celery); `now` es UTC naive."""
    stats = SweepStats()
    if not cfg.system_enabled():
        stats.off = True
        return stats  # ni una consulta: ni ajustes, ni Redis, ni BD
    started = _clock()
    max_seconds = max(1, int(app_globals.REMINDER_SWEEP_MAX_SECONDS))
    deadline = started + max_seconds
    now = now if now is not None else datetime.datetime.utcnow()

    lock = _acquire_lock(max_seconds + 60)
    if lock is False:
        stats.locked = True
        return stats
    try:
        with _count_queries(stats):
            _run(enqueue, now, deadline, stats, _uuid)
    finally:
        if lock:
            try:
                delete_key_value_cache(LOCK_KEY)
            except Exception:
                pass  # caduca solo
        stats.seconds = _clock() - started
        app_globals.log(f'Reminder sweep: {stats.summary()}', uuid=_uuid, level='ERROR' if stats.errors else 'INFO', event='reminder.sweep')
    return stats


def _run(enqueue, now, deadline, stats, uuid=None):
    try:
        stats.recovered = rcl.recover_expired_claims(now=now, limit=_batch())
    except Exception as e:
        db.session.rollback()
        stats.errors += 1
        app_globals.log('Reminder sweep: could not recover the expired claims.', level='ERROR', error=e)

    active = cfg.active_locals()
    stats.locals = len(active)
    if not active:
        return
    confirmed_id = db.session.query(StatusModel.id).filter(StatusModel.status == app_globals.CONFIRMED_STATUS).scalar()
    for local_id, settings in active.items():
        workers = cfg.local_worker_ids(local_id)
        if not workers or confirmed_id is None:
            continue
        try:
            _discover(local_id, settings, workers, confirmed_id, now, deadline, stats)
        except Exception as e:  # un local con problemas (p. ej. consulta abortada por el tope) no detiene a los demás
            db.session.rollback()
            stats.errors += 1
            app_globals.log(f"Reminder sweep: local '{local_id}' failed.", level='ERROR', error=e)
        if stats.truncated:
            break
    try:
        _enqueue_due(active, now, enqueue, deadline if not stats.truncated else _clock() + 5, stats)
    except Exception as e:
        db.session.rollback()
        stats.errors += 1
        app_globals.log('Reminder sweep: could not enqueue the due reminders.', level='ERROR', error=e)
    _monitor(active, now, stats, uuid)


def _monitor(active, now, stats, uuid):
    """Avisos de salud al final de la pasada. Un fallo aquí nunca rompe el barrido."""
    try:
        report = monitor.check(now, active, recovered=stats.recovered, _uuid=uuid)
    except Exception as e:
        db.session.rollback()
        app_globals.log('Reminder sweep: the health check failed.', uuid=uuid, level='WARNING', error=e)
        return
    stats.retrying, stats.overdue = report.retrying, report.overdue
    stats.sending_expired, stats.abandoned_recent, stats.alerts = report.sending_expired, report.abandoned_recent, report.alerts
