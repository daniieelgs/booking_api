"""Revisión agregada de los recordatorios (F1.10): contadores por local para vigilar el despliegue. Solo lectura.

Lo usa `scripts/reminder_review.py`. Por local devuelve los ajustes vigentes, las inscripciones por origen, los bloqueos y los
recordatorios por estado: los **terminales** de los últimos `days` días (por `datetime_created`) y los **vivos** (`pending`,
`sending`) siempre, vengan de cuando vengan, porque son los que pueden estar atascados.

Claves de `LocalReview.reminders`:

- `sent`: enviados.
- `pending`: esperando su hora (aún sin intentos). `due_now` es cuántos de ellos (o de los reintentos) ya tocan.
- `retrying`: `pending` con al menos un intento fallido (el "failed" del diseño; se reintenta con espera lineal).
- `sending`: reclamados ahora mismo; `sending_expired`: de esos, los que han pasado la caducidad del claim (un worker murió: el barrido
  los rescata en la siguiente pasada; si el número no baja, algo va mal).
- `abandoned`: sin intentos restantes.
- `cancelled`, `moved`, `opted_out`, `blocked`, `no_contact`, `too_late`: omitidos al revalidar justo antes de enviar.

El local de un recordatorio sale de su reserva (worker -> grupo de trabajo -> local), como en el resto del sistema.
"""
import datetime
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, Optional

from sqlalchemy import case, func, or_

from db import db
from helpers.ClientBackfill import _locals_by_worker
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.excluded_phone import ExcludedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_PENDING, REMINDER_SENDING
from models.reminder_enrollment import ReminderEnrollmentModel

DEFAULT_DAYS = 30


@dataclass
class LocalReview:
    local_id: str
    enabled: Optional[bool] = None  # None = sin fila en local_reminder_settings
    rollout_mode: Optional[str] = None
    rollout_percent: Optional[int] = None
    enrollments: Counter = field(default_factory=Counter)  # {(canal, origen): n}
    blocked_emails: int = 0
    blocked_phones: int = 0
    excluded_phones: int = 0  # teléfonos que no cuentan como cliente (#177)
    reminders: Counter = field(default_factory=Counter)
    due_now: int = 0


def _bump(reviews: Dict[str, LocalReview], local_id: str) -> LocalReview:
    if local_id not in reviews:
        reviews[local_id] = LocalReview(local_id)
    return reviews[local_id]


def review(local_id: Optional[str] = None, days: int = DEFAULT_DAYS, now: Optional[datetime.datetime] = None) -> Dict[str, LocalReview]:
    """`{local_id: LocalReview}`; con `local_id` solo ese local. `now` es UTC naive."""
    now = now if now is not None else datetime.datetime.utcnow()
    since = now - datetime.timedelta(days=max(0, int(days)))
    reviews: Dict[str, LocalReview] = {}

    settings = db.session.query(LocalReminderSettingsModel)
    if local_id:
        settings = settings.filter(LocalReminderSettingsModel.local_id == local_id)
    for row in settings:
        found = _bump(reviews, row.local_id)
        found.enabled, found.rollout_mode, found.rollout_percent = bool(row.enabled), row.rollout_mode, row.rollout_percent

    enrollments = (db.session.query(ClientModel.local_id, ReminderEnrollmentModel.channel, ReminderEnrollmentModel.source, func.count())
                   .join(ClientModel, ClientModel.id == ReminderEnrollmentModel.client_id)
                   .group_by(ClientModel.local_id, ReminderEnrollmentModel.channel, ReminderEnrollmentModel.source))
    if local_id:
        enrollments = enrollments.filter(ClientModel.local_id == local_id)
    for owner, channel, source, count in enrollments:
        _bump(reviews, owner).enrollments[(channel, source)] += count
    for model, attribute in ((BlockedEmailModel, 'blocked_emails'), (BlockedPhoneModel, 'blocked_phones'),
                             (ExcludedPhoneModel, 'excluded_phones')):
        query = db.session.query(model.local_id, func.count()).group_by(model.local_id)
        if local_id:
            query = query.filter(model.local_id == local_id)
        for owner, count in query:
            setattr(_bump(reviews, owner), attribute, count)

    tried = case((ReminderModel.attempts > 0, 1), else_=0)
    due = case((ReminderModel.next_attempt_at <= now, 1), else_=0)
    rows = (db.session.query(BookingModel.worker_id, ReminderModel.status, tried, due, func.count())
            .join(BookingModel, BookingModel.id == ReminderModel.booking_id)
            .filter(or_(ReminderModel.status.in_((REMINDER_PENDING, REMINDER_SENDING)), ReminderModel.datetime_created >= since))
            .group_by(BookingModel.worker_id, ReminderModel.status, tried, due).all())
    owners = _locals_by_worker({w for w, *_ in rows if w is not None}) if rows else {}
    totals = defaultdict(Counter)
    for worker_id, status, was_tried, is_due, count in rows:
        owner = owners.get(worker_id)
        if owner is None or (local_id and owner != local_id):
            continue
        counter = totals[owner]
        if status == REMINDER_PENDING:
            counter['retrying' if was_tried else 'pending'] += count
            counter['due_now'] += count if is_due else 0
        elif status == REMINDER_SENDING:
            counter['sending'] += count
            counter['sending_expired'] += count if is_due else 0
        else:
            counter[status] += count
    for owner, counter in totals.items():
        found = _bump(reviews, owner)
        found.due_now = counter.pop('due_now', 0)
        found.reminders = counter
    return reviews
