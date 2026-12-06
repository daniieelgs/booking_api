"""Relleno de `client_preference` (#240): copia la última decisión de recordatorios de cada cliente desde `reminder_consent`.

La lógica vive aquí para poder probarla; `scripts/backfill_client_preferences.py` es solo la línea de comandos.

- Para cada cliente, la decisión de su reserva más reciente (la misma regla que usaba la lectura antes de #240: por
  `booking.datetime_created` y, a igualdad, por el id del consentimiento). Se guarda con su texto y el instante de esa decisión
  (`reminder_consent.datetime_created`, UTC).
- Idempotente y re-ejecutable: no toca una preferencia que ya tenga una decisión igual o más reciente, así que se puede repetir
  tras desplegar el código nuevo (que ya escribe la preferencia al reservar) para recoger lo que escribió el código antiguo.
- Lotes de clientes acotados por id, una transacción corta por lote y una pausa entre lotes; `dry_run` no escribe nada.
- No toca `booking` ni `reminder_consent`: solo lee de ellas, así que no afecta al trigger `before_update_booking`.
"""
import datetime
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

from sqlalchemy.exc import IntegrityError

from db import db
from helpers.ClientPreferenceController import set_preference
from models.booking import BookingModel
from models.client import ClientModel
from models.client_preference import ClientPreferenceModel, PURPOSE_REMINDERS
from models.reminder_consent import ReminderConsentModel

DEFAULT_BATCH_SIZE = 500
DEFAULT_PAUSE_SECONDS = 0.2

Decision = Tuple[bool, str, datetime.datetime]  # (accepted, texto, instante UTC de la decisión)


@dataclass
class PreferenceBackfillSummary:
    """Qué hizo (o habría hecho, con `dry_run`) una ejecución."""
    scanned: int = 0        # clientes revisados
    created: int = 0        # preferencias nuevas (o que se crearían)
    updated: int = 0        # preferencias sustituidas por una decisión más reciente
    unchanged: int = 0      # ya tenían esa decisión (o una más reciente)
    no_decision: int = 0    # clientes que nunca decidieron: no tienen fila
    batches: int = 0
    dry_run: bool = False


def _latest_decisions(client_ids) -> Dict[int, Decision]:
    """Decisión más reciente de cada cliente de `client_ids`, en una sola consulta."""
    latest = {}
    for client_id, accepted, text, decided, created, consent_id in (
            db.session.query(BookingModel.client_id, ReminderConsentModel.accepted, ReminderConsentModel.consent_text,
                             ReminderConsentModel.datetime_created, BookingModel.datetime_created, ReminderConsentModel.id)
            .join(BookingModel, BookingModel.id == ReminderConsentModel.booking_id)
            .filter(BookingModel.client_id.in_(client_ids))):
        key = (created or datetime.datetime.min, consent_id)
        if client_id not in latest or key > latest[client_id][0]:
            latest[client_id] = (key, (bool(accepted), text, decided))
    return {client_id: value for client_id, (_key, value) in latest.items()}


def _apply_batch(decisions: Dict[int, Decision], summary: PreferenceBackfillSummary, dry_run: bool) -> None:
    """Crea o sustituye las preferencias del lote y cuenta lo hecho. Una sola transacción por lote."""
    existing = {row.client_id: row for row in ClientPreferenceModel.query.filter(
        ClientPreferenceModel.purpose == PURPOSE_REMINDERS, ClientPreferenceModel.client_id.in_(list(decisions)))}
    created = updated = unchanged = 0
    for client_id, (accepted, text, decided) in decisions.items():
        row = existing.get(client_id)
        if row is None:
            created += 1
            if not dry_run:
                db.session.add(ClientPreferenceModel(client_id=client_id, purpose=PURPOSE_REMINDERS, accepted=accepted,
                                                     consent_text=text, datetime_created=decided))
        elif row.datetime_created < decided:
            updated += 1
            if not dry_run:
                row.accepted, row.consent_text, row.datetime_created = accepted, text, decided
        else:
            unchanged += 1
    if not dry_run:
        try:
            db.session.commit()
        except IntegrityError:
            # Una reserva real creó alguna fila mientras tanto: se rehace el lote cliente a cliente con la regla "la última gana".
            db.session.rollback()
            for client_id, (accepted, text, decided) in decisions.items():
                set_preference(client_id, accepted, text, decided)
    summary.created += created
    summary.updated += updated
    summary.unchanged += unchanged


def backfill_client_preferences(batch_size: int = DEFAULT_BATCH_SIZE, pause_seconds: float = DEFAULT_PAUSE_SECONDS,
                                dry_run: bool = False, local_id: Optional[str] = None,
                                sleep: Callable[[float], None] = time.sleep) -> PreferenceBackfillSummary:
    """Rellena `client_preference` desde `reminder_consent`. Devuelve el resumen. `local_id` limita a un local."""
    if batch_size < 1:
        raise ValueError('batch_size debe ser positivo')
    summary = PreferenceBackfillSummary(dry_run=dry_run)
    last_id = 0
    while True:
        query = db.session.query(ClientModel.id).filter(ClientModel.id > last_id)
        if local_id is not None:
            query = query.filter(ClientModel.local_id == local_id)
        client_ids = [cid for (cid,) in query.order_by(ClientModel.id).limit(batch_size)]
        if not client_ids:
            break
        last_id = client_ids[-1]
        summary.batches += 1
        summary.scanned += len(client_ids)
        decisions = _latest_decisions(client_ids)
        summary.no_decision += len(client_ids) - len(decisions)
        if decisions:
            _apply_batch(decisions, summary, dry_run)
        if len(client_ids) == batch_size and pause_seconds:
            sleep(pause_seconds)
    return summary
