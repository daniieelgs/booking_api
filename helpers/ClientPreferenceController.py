"""Preferencia vigente de un cliente (#240): leerla, guardarla y, mientras dure la transición, derivarla de las reservas.

`client_preference` guarda la última decisión explícita del cliente por finalidad (hoy `reminders`), con el texto que vio y el
instante. Cuelga del cliente, no de la reserva, para sobrevivir al borrado de las reservas a los 12 meses (#220).

La casilla de cada reserva sigue en `reminder_consent` (es lo que decide si ESA reserva recibe recordatorio); `client_preference`
es la decisión permanente del cliente. Una decisión nueva sustituye a la anterior.

**Transición.** Hasta que el relleno (`scripts/backfill_client_preferences.py`) esté aplicado y verificado, un cliente puede no tener
fila y sí decisiones en `reminder_consent`. Para no tratar a quien rechazó como si no hubiera decidido, `reminder_preferences` cae
a la regla antigua (la decisión de su reserva más reciente) cuando no hay fila. Ese respaldo se puede quitar cuando el relleno esté
verificado en producción.
"""
import datetime
from typing import Dict, Iterable, Optional, Tuple

from sqlalchemy.exc import IntegrityError

from db import db
from models.booking import BookingModel
from models.client_preference import ClientPreferenceModel, PURPOSE_REMINDERS
from models.reminder_consent import ReminderConsentModel

Preference = Tuple[bool, str]  # (accepted, texto que vio el cliente)
SET_RETRIES = 3


def set_preference(client_id: int, accepted: bool, consent_text: str, decided_at: Optional[datetime.datetime] = None,
                   purpose: str = PURPOSE_REMINDERS, session=None) -> bool:
    """Guarda la decisión del cliente. La última gana: una anterior a la ya guardada no la sustituye.

    `decided_at` es el instante UTC de la decisión (por defecto, ahora). Devuelve `True` si la fila quedó con esta decisión.
    Seguro con procesos concurrentes: si otro crea la fila a la vez, se relee y se aplica la misma regla.
    """
    session = session or db.session
    decided_at = decided_at or datetime.datetime.utcnow()
    for _ in range(SET_RETRIES):
        row = session.query(ClientPreferenceModel).filter_by(client_id=client_id, purpose=purpose).first()
        if row is None:
            session.add(ClientPreferenceModel(client_id=client_id, purpose=purpose, accepted=bool(accepted),
                                              consent_text=consent_text, datetime_created=decided_at))
        elif row.datetime_created <= decided_at:
            row.accepted, row.consent_text, row.datetime_created = bool(accepted), consent_text, decided_at
        else:
            return False  # ya hay una decisión más reciente
        try:
            session.commit()
            return True
        except IntegrityError:
            session.rollback()  # otro proceso creó la fila justo ahora: se vuelve a leer
    raise RuntimeError('no se pudo guardar la preferencia del cliente')


def legacy_reminder_preferences(session, client_ids: Iterable[int]) -> Dict[int, Preference]:
    """Regla antigua: la decisión de la reserva más reciente de cada cliente (`reminder_consent`), en una sola consulta."""
    client_ids = set(client_ids)
    if not client_ids:
        return {}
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


def reminder_preferences(session, client_ids: Iterable[int]) -> Dict[int, Preference]:
    """`{client_id: (accepted, texto)}` de los clientes que han decidido; los que nunca decidieron no aparecen.

    Lee `client_preference` y, para los que aún no tienen fila (transición), cae a la regla antigua. Dos consultas `IN` como
    mucho por llamada.
    """
    client_ids = set(client_ids)
    if not client_ids:
        return {}
    found = {client_id: (bool(accepted), text) for client_id, accepted, text in
             session.query(ClientPreferenceModel.client_id, ClientPreferenceModel.accepted, ClientPreferenceModel.consent_text)
             .filter(ClientPreferenceModel.purpose == PURPOSE_REMINDERS, ClientPreferenceModel.client_id.in_(client_ids))}
    missing = client_ids - set(found)
    if missing:
        found.update(legacy_reminder_preferences(session, missing))
    return found
