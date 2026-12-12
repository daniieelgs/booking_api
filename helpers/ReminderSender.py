"""Envío de un recordatorio por email (F1.7): reclama la fila, revalida con los datos de ahora, envía y cierra el intento.

`send_reminder(reminder_id)` es lo que ejecuta `send_reminder_task`; vive aquí, sin Celery, para poder probarlo. Orden:

1. Comprobaciones baratas que **no gastan un intento**: sistema encendido, fila `pending`, local activado con ajustes válidos, canal
   email (el de WhatsApp es de la fase 2) y fuera de la franja de silencio. Si alguna falla, la fila se queda como está.
2. `claim` (F1.6): solo gana uno, aunque la tarea se entregue dos veces o corra en los dos servidores.
3. **Revalidación** con los datos actuales (`ReminderController.should_skip`): la reserva sigue confirmada y a la misma hora, tiene email,
   hay consentimiento vigente (el de la reserva y la última decisión del cliente), el email no está bloqueado y faltan más de
   `min_minutes`. Si no, la fila pasa a su estado terminal (`cancelled`, `moved`, `no_contact`, `opted_out`, `blocked`, `too_late`) y no
   sale ningún correo.
4. Token de la reserva (como los demás correos), render de la plantilla y envío con `mail_local_sender` (rotación de proveedores y cuotas
   de siempre; **sin presupuesto aparte**: hay cuota de sobra).
5. Cierre guardado por el número de intento: `sent`, o fallo con espera lineal (`pending`) y, agotados los intentos, `abandoned`.

El cliente se resuelve por el **teléfono actual** de la reserva, no por `booking.client_id` (que puede estar desfasado). Todo instante es
UTC naive; las horas de la reserva son hora local del local.

Garantía: **como mucho un correo por (reserva, hora de cita) salvo caída justo entre el envío y el cierre**: si el worker muere después
de que el proveedor SMTP acepte el mensaje y antes de marcar `sent`, el rescate del claim reintentará y puede duplicarlo. Es el
precio de no perder nunca un recordatorio; la caducidad del claim (`REMINDER_CLAIM_TTL`) es mucho mayor que un envío.
"""
import datetime
from typing import Optional

import pytz

from db import db
from globals import USER_ROLE, log
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from helpers import ReminderController as rc
from helpers.BookingController import calculateExpireBookingToken
from helpers.EmailController import send_reminder_booking_mail
from helpers.PhoneHelper import normalize_phone
from helpers.ReminderConsentController import is_email_blocked, normalize_email
from helpers.security import generateTokens
from helpers.ExcludedPhones import is_excluded
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_PENDING
from models.reminder_consent import ReminderConsentModel

# Resultados de `send_reminder` (para el log y los tests).
OUTCOME_SENT = 'sent'
OUTCOME_FAILED = 'failed'  # fallo de envío; se reintentará
OUTCOME_ABANDONED = 'abandoned'  # fallo de envío sin intentos restantes
OUTCOME_SKIPPED = 'skipped:'  # + motivo terminal
OUTCOME_OFF = 'off'  # sistema apagado
OUTCOME_LOCAL_OFF = 'local_off'
OUTCOME_MISSING = 'missing'
OUTCOME_NOT_PENDING = 'not_pending'
OUTCOME_UNSUPPORTED_CHANNEL = 'unsupported_channel'
OUTCOME_QUIET = 'quiet'
OUTCOME_NOT_CLAIMED = 'not_claimed'


def utc_to_local_naive(moment: datetime.datetime, location: str) -> datetime.datetime:
    """Instante UTC naive -> hora de reloj ingenua en la zona del local (como las horas de la reserva)."""
    return pytz.utc.localize(moment).astimezone(pytz.timezone(location)).replace(tzinfo=None)


def client_preference(client: Optional[ClientModel]):
    """Última decisión de consentimiento del cliente: `(accepted, texto)` o `(None, None)` si nunca decidió.

    Es la decisión de su reserva más reciente (por `datetime_created`); no se guarda aparte.
    """
    if client is None:
        return None, None
    row = (db.session.query(ReminderConsentModel.accepted, ReminderConsentModel.consent_text)
           .join(BookingModel, BookingModel.id == ReminderConsentModel.booking_id)
           .filter(BookingModel.client_id == client.id)
           .order_by(BookingModel.datetime_created.desc(), ReminderConsentModel.id.desc()).first())
    return (bool(row[0]), row[1]) if row else (None, None)


def build_infos(booking: BookingModel, local_id: str, location: str):
    """`(BookingInfo, ClientInfo)` con los datos actuales de la reserva, para las reglas de F1.1."""
    phone = normalize_phone(booking.client_tlf)
    client = ClientModel.query.filter_by(local_id=local_id, phone_norm=phone).first() if phone else None
    consent = ReminderConsentModel.query.filter_by(booking_id=booking.id).first()
    email = normalize_email(booking.client_email)

    booking_info = rc.BookingInfo(
        status=booking.status.status, datetime_init=booking.datetime_init,
        datetime_created=rc.booking_created_local(booking.datetime_created, booking.datetime_init, location),
        opt_in=bool(consent and consent.accepted),
        email=email, phone=phone)
    accepted, text = client_preference(client)
    client_info = rc.ClientInfo(
        opt_in=accepted, opt_in_text=text,
        email_blocked=bool(email) and is_email_blocked(local_id, email),
        phone_blocked=bool(phone) and BlockedPhoneModel.query.filter_by(local_id=local_id, phone_norm=phone).first() is not None,
        excluded=bool(phone) and is_excluded(local_id, phone))
    return booking_info, client_info


def send_reminder(reminder_id: int, now: Optional[datetime.datetime] = None, _uuid=None) -> str:
    """Envía el recordatorio `reminder_id` si procede y devuelve qué ocurrió (`OUTCOME_*`). `now` es UTC naive."""
    if not cfg.system_enabled():
        return OUTCOME_OFF
    now = now if now is not None else datetime.datetime.utcnow()
    now_aware = pytz.utc.localize(now)

    reminder = db.session.get(ReminderModel, reminder_id)
    if reminder is None:
        return OUTCOME_MISSING
    if reminder.status != REMINDER_PENDING:
        return OUTCOME_NOT_PENDING
    booking = db.session.get(BookingModel, reminder.booking_id)
    if booking is None:
        return OUTCOME_MISSING
    local_id = booking.local_id
    settings = cfg.get_local_settings(local_id)
    if settings is None or not settings.enabled:
        return OUTCOME_LOCAL_OFF
    channel = reminder.channel
    if channel != rc.CHANNEL_EMAIL:
        return OUTCOME_UNSUPPORTED_CHANNEL
    if not rc.can_send_now(now_aware, settings):
        return OUTCOME_QUIET

    attempt = rcl.claim(reminder_id, now=now)
    if attempt is None:
        return OUTCOME_NOT_CLAIMED

    try:
        db.session.refresh(booking)  # datos de ahora, no los de antes del claim
        booking_info, client_info = build_infos(booking, local_id, settings.location)
        reason = rc.should_skip(booking_info, client_info, reminder.appointment_start, channel, now_aware, settings)
        if reason:
            rcl.mark_skipped(reminder_id, attempt, reason, now=now)
            log(f"Reminder '{reminder_id}' skipped: {reason}.", uuid=_uuid, event='reminder.skipped', origin_uuid=booking.uuid_log, booking_id=booking.id, local_id=local_id, reminder_id=reminder_id, reason=str(reason))
            return OUTCOME_SKIPPED + reason

        local = db.session.get(LocalModel, local_id)
        token = generateTokens(booking.id, local_id, refresh_token=True,
                               expire_refresh=calculateExpireBookingToken(booking.datetime_end, local.location),
                               user_role=USER_ROLE)
        sent = send_reminder_booking_mail(local, booking, token, settings.unsubscribe_link, _uuid=_uuid)
        if not sent:
            raise RuntimeError('the mail could not be sent')
    except Exception as e:
        db.session.rollback()
        status = rcl.mark_failed(reminder_id, attempt, now=now)
        log(f"Reminder '{reminder_id}' failed (attempt {attempt}); status: {status}.", uuid=_uuid, level='ERROR' if status == 'abandoned' else 'WARNING', event='reminder.failed', origin_uuid=booking.uuid_log, booking_id=booking.id, local_id=local_id, reminder_id=reminder_id, attempt=attempt, outcome=status, error=e)
        return OUTCOME_ABANDONED if status == 'abandoned' else OUTCOME_FAILED

    if not rcl.mark_sent(reminder_id, attempt, now=now):
        log(f"Reminder '{reminder_id}' was sent but its claim had expired; the row was not closed.", uuid=_uuid,
            level='ERROR', event='reminder.claim_expired', origin_uuid=booking.uuid_log, booking_id=booking.id, local_id=local_id, reminder_id=reminder_id)
    log(f"Reminder '{reminder_id}' sent.", uuid=_uuid, event='reminder.sent', origin_uuid=booking.uuid_log, booking_id=booking.id, local_id=local_id, reminder_id=reminder_id, attempt=attempt)
    return OUTCOME_SENT
