"""Consentimiento y bajas de los recordatorios (F1.4).

Lo que escribe el `POST` público de la reserva y la baja del email, sobre las tablas de F1.2:
- `client`: identidad por (local, teléfono normalizado). Se crea al reservar con un teléfono utilizable.
- `reminder_consent`: la decisión de la casilla de ESA reserva, con una copia del texto vigente. Sin fila = no acepta.
- `blocked_email`: baja por destino. Gana sobre cualquier casilla posterior y solo la levanta el salón a mano.

El vínculo reserva-cliente se mantiene SIEMPRE, con o sin recordatorios: `client` ya no es solo del sistema de recordatorios,
también identifica a los clientes frecuentes para análisis y estudios de clientela. El consentimiento y el anuncio de la
casilla dependen solo del ajuste del local (BD compartida), no de `REMINDER_ENABLED`, que es el interruptor del envío de
cada servidor: así el secundario, que no envía, acepta y guarda igual que el primario.
Nada de esto puede romper una reserva: los fallos se registran en el log y se sigue. Quien llama ya ha confirmado la
reserva en la BD.
"""
from typing import Optional

from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import addAndCommit, db, rollback
from globals import log
from helpers.PhoneHelper import normalize_phone
from helpers.PrivacyKeys import PSEUDONYM_PREFIX, pseudonym
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.client import ClientModel
from models.local_reminder_settings import DEFAULT_CONSENT_TEXT, LocalReminderSettingsModel
from models.reminder_consent import ReminderConsentModel

BLOCK_SOURCE_UNSUBSCRIBE = 'unsubscribe'
CREATE_RETRIES = 3


def normalize_email(raw) -> Optional[str]:
    """Email normalizado (sin espacios, en minúsculas) o `None` si no hay uno con forma de dirección."""
    if raw is None:
        return None
    email = str(raw).strip().lower()
    local, _, domain = email.partition('@')
    return email if local and '.' in domain and ' ' not in email else None


def get_reminder_settings(local_id):
    return LocalReminderSettingsModel.query.filter_by(local_id=local_id).first()


def public_reminder_info(local_id) -> dict:
    """Lo que necesita el frontend para pintar la casilla: si hay recordatorios y el texto.

    Depende solo del ajuste del local, que vive en la BD compartida: así el primario y el secundario responden lo mismo.
    `REMINDER_ENABLED` (entorno de cada servidor) gobierna el envío, no la captación del consentimiento. Sin ajustes del
    local, `reminders_enabled` es `False`.
    """
    settings = get_reminder_settings(local_id)
    if settings is None:
        return {'reminders_enabled': False, 'consent_text': DEFAULT_CONSENT_TEXT}
    return {'reminders_enabled': bool(settings.enabled), 'consent_text': settings.consent_text}


def resolve_client(local_id, phone_norm) -> ClientModel:
    """El cliente del local con ese teléfono, creándolo si no existe (sin fallar si otro proceso lo crea a la vez)."""
    for _ in range(CREATE_RETRIES):
        client = ClientModel.query.filter_by(local_id=local_id, phone_norm=phone_norm).first()
        if client:
            return client
        try:
            client = ClientModel(local_id=local_id, phone_norm=phone_norm)
            addAndCommit(client)
            return client
        except IntegrityError:
            continue  # otro proceso (o el relleno) lo creó justo ahora: se vuelve a leer
    raise RuntimeError('no se pudo resolver el cliente')


def record_consent(booking, local_id, accepted: bool) -> ReminderConsentModel:
    """Guarda la decisión de la casilla de la reserva con el texto vigente. Una sola vez por reserva (idempotente)."""
    existing = ReminderConsentModel.query.filter_by(booking_id=booking.id).first()
    if existing:
        return existing
    settings = get_reminder_settings(local_id)
    consent = ReminderConsentModel(booking_id=booking.id, accepted=bool(accepted),
                                   consent_text=settings.consent_text if settings else DEFAULT_CONSENT_TEXT)
    addAndCommit(consent)
    return consent


def sync_booking_client(booking, local_id, _uuid=None) -> None:
    """Deja `booking.client_id` al día con el teléfono actual de la reserva (tras crearla o modificarla).

    - Con un teléfono utilizable la reserva queda enlazada a su cliente (se crea o se reutiliza).
    - Si el teléfono ya no es utilizable, se desenlaza. Si ya está bien enlazada no se escribe nada.
    Se mantiene siempre, esté o no activado el sistema de recordatorios. Nunca lanza: una reserva no falla por esto.
    """
    try:
        phone = normalize_phone(booking.client_tlf)
        current = db.session.get(ClientModel, booking.client_id) if booking.client_id else None
        if phone is None:
            target_id = None
        elif current is not None and current.phone_norm == phone and current.local_id == local_id:
            return
        else:
            target_id = resolve_client(local_id, phone).id
        if booking.client_id != target_id:
            booking.client_id = target_id
            addAndCommit(booking)
    except Exception as e:
        rollback()
        log(f"Could not sync the client of booking '{booking.id}'.", uuid=_uuid, level='ERROR', error=e)


def register_booking_reminder_data(booking, local_id, opt_in: Optional[bool], _uuid=None) -> None:
    """Enlaza la reserva con su cliente y guarda su consentimiento. `opt_in` es `None` si el POST no traía el campo.

    El enlace con el cliente se hace siempre. Con `opt_in` explícito (`True` o `False`) se guarda la decisión, en cualquier
    servidor (también en el secundario, que no envía pero comparte la BD); sin el campo no se guarda nada (= no acepta).
    Nunca lanza.
    """
    sync_booking_client(booking, local_id, _uuid)
    if opt_in is None:
        return
    try:
        record_consent(booking, local_id, opt_in)
    except Exception as e:
        rollback()
        log(f"Could not record the reminder consent of booking '{booking.id}'.", uuid=_uuid, level='ERROR', error=e)


def _blocked_among(session, model, column, channel, local_id, values) -> set:
    """Valores de `values` con baja en `local_id`: en claro o **seudonimizada** (`hmac:...`, la baja de alguien suprimido, #224). Si hay bajas seudonimizadas y no hay
    `PRIVACY_HMAC_KEY` en este proceso no se puede comprobar ninguna: **por seguridad se trata todo como bloqueado** y se avisa a gritos (escribir a quien pidió no
    recibir es peor que no escribir a nadie un rato)."""
    values = {v for v in values if v}
    if not values:
        return set()
    keys = {v: v for v in values}
    if app_globals.PRIVACY_HMAC_KEY:
        keys.update({pseudonym(local_id, channel, v): v for v in values})
    elif session.query(column).filter(model.local_id == local_id, column.like(PSEUDONYM_PREFIX + '%')).first() is not None:
        log('There are pseudonymized opt-outs but PRIVACY_HMAC_KEY is not set in this process: treating every recipient as blocked.', level='ERROR',
            event='privacy.blocklist_unverifiable', local_id=local_id)
        return set(values)
    found = {k for (k,) in session.query(column).filter(model.local_id == local_id, column.in_(list(keys)))}
    return {keys[k] for k in found}


def blocked_emails_among(session, local_id, emails) -> set:
    return _blocked_among(session, BlockedEmailModel, BlockedEmailModel.email_norm, 'email', local_id, emails)


def blocked_phones_among(session, local_id, phones) -> set:
    return _blocked_among(session, BlockedPhoneModel, BlockedPhoneModel.phone_norm, 'phone', local_id, phones)


def is_email_blocked(local_id, email) -> bool:
    email_norm = normalize_email(email)
    return bool(email_norm) and bool(blocked_emails_among(db.session, local_id, {email_norm}))


def is_phone_blocked(local_id, phone_norm) -> bool:
    return bool(phone_norm) and bool(blocked_phones_among(db.session, local_id, {phone_norm}))


def block_email(local_id, email, source=BLOCK_SOURCE_UNSUBSCRIBE) -> bool:
    """Bloquea un email en un local. Idempotente: devuelve `True` si lo bloqueó ahora y `False` si ya lo estaba."""
    email_norm = normalize_email(email)
    if not email_norm:
        raise ValueError('email no válido')
    if is_email_blocked(local_id, email_norm):
        return False
    try:
        addAndCommit(BlockedEmailModel(local_id=local_id, email_norm=email_norm, source=source))
        return True
    except IntegrityError:
        return False  # otra petición lo bloqueó a la vez
