"""Reglas de negocio del recordatorio de reserva (funciones puras).

Sin BD, sin Redis, sin Celery: todo entra por parámetros y sale por el valor devuelto, así se puede testear a fondo.
Los `datetime` de la BD son ingenuos y significan hora de reloj en la zona del local (`LocalModel.location`); aquí se
localizan con `naiveToAware` y se comparan con un `now` consciente de zona (`DatetimeHelper.now(location)`).

Convenciones:
- Las horas de antelación son horas **reales** transcurridas (se resta en UTC y se vuelve a la zona del local), así que
  un cambio de hora de verano/invierno de por medio no desplaza el instante por una hora de reloj ingenua.
- La franja de silencio incluye su inicio y excluye su final (21:00 está dentro; 08:00 ya no).
- Ninguna función escribe ni lee estado: el barrido (`reminder_sweep`) y la tarea de envío usan estas reglas.
"""
import datetime
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence, Tuple

import pytz

from globals import CONFIRMED_STATUS
from helpers.DatetimeHelper import naiveToAware

CHANNEL_EMAIL = 'email'
CHANNEL_WHATSAPP = 'whatsapp'
CHANNELS = (CHANNEL_EMAIL, CHANNEL_WHATSAPP)

ROLLOUT_ALLOWLIST = 'allowlist'
ROLLOUT_PERCENT = 'percent'
ROLLOUT_ALL = 'all'
ROLLOUT_MODES = (ROLLOUT_ALLOWLIST, ROLLOUT_PERCENT, ROLLOUT_ALL)

BUTTON_CANCEL = 'cancel'
BUTTON_UPDATE = 'update'

# Motivos de `skipped` al revalidar justo antes de enviar.
SKIP_TOO_LATE = 'too_late'
SKIP_CANCELLED = 'cancelled'
SKIP_MOVED = 'moved'
SKIP_NO_CONTACT = 'no_contact'
SKIP_OPTED_OUT = 'opted_out'

# Motivos por los que una reserva no es elegible (se omite sin crear fila).
NOT_ELIGIBLE_SYSTEM_DISABLED = 'system_disabled'
NOT_ELIGIBLE_DISABLED = 'disabled'
NOT_ELIGIBLE_NOT_CONFIRMED = 'not_confirmed'
NOT_ELIGIBLE_PAST = 'past'
NOT_ELIGIBLE_BOOKING_OPT_OUT = 'booking_opt_out'
NOT_ELIGIBLE_CLIENT_OPT_OUT = 'client_opt_out'
NOT_ELIGIBLE_BLOCKED = 'blocked'
NOT_ELIGIBLE_NOT_ENROLLED = 'not_enrolled'
NOT_ELIGIBLE_NOT_ACTIVATED = 'not_activated'
NOT_ELIGIBLE_BEFORE_ACTIVATION = 'before_activation'
NOT_ELIGIBLE_NO_DESTINATION = 'no_destination'

DEFAULT_HOURS_BEFORE = 24
DEFAULT_MIN_MINUTES = 60
DEFAULT_QUIET_START = datetime.time(21, 0)
DEFAULT_QUIET_END = datetime.time(8, 0)


@dataclass(frozen=True)
class ReminderSettings:
    """Ajustes de recordatorio de un local ya validados."""
    location: str
    enabled: bool = False
    activated_at: Optional[datetime.datetime] = None  # ingenuo, hora local; lo gestiona el sistema
    channel: str = CHANNEL_EMAIL
    rollout_mode: str = ROLLOUT_ALLOWLIST
    rollout_percent: int = 0
    hours_before: int = DEFAULT_HOURS_BEFORE
    quiet_start: Optional[datetime.time] = DEFAULT_QUIET_START
    quiet_end: Optional[datetime.time] = DEFAULT_QUIET_END
    min_minutes: int = DEFAULT_MIN_MINUTES
    buttons: Tuple[str, ...] = (BUTTON_CANCEL,)


@dataclass(frozen=True)
class BookingInfo:
    """Lo mínimo de una reserva que necesitan las reglas."""
    status: str
    datetime_init: datetime.datetime  # ingenuo, hora local
    datetime_created: datetime.datetime  # ingenuo, hora local
    opt_in: bool = False  # `booking.reminder_opt_in`: por defecto no acepta
    email: Optional[str] = None
    phone: Optional[str] = None  # teléfono normalizado válido para WhatsApp, si lo hay


@dataclass(frozen=True)
class ClientInfo:
    """Preferencia vigente del cliente (tabla `client`); `None` en `opt_in` = sin respuesta."""
    opt_in: Optional[bool] = None
    blocked: bool = False
    opt_in_text_version: Optional[str] = None


# --------------------------------------------------------------------------------------------------------------------
# Validación de ajustes
# --------------------------------------------------------------------------------------------------------------------

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_settings(raw: Mapping) -> Tuple[Optional[ReminderSettings], Sequence[str]]:
    """Valida los ajustes de un local tal como salen de la BD.

    Devuelve `(ajustes, [])` si son válidos o `(None, errores)` si no: el llamador debe tratar el local como apagado y
    registrar los errores. Las claves ausentes toman su valor por defecto; `location` es obligatoria.
    """
    errors = []
    location = raw.get('location')
    if location not in pytz.all_timezones_set:
        errors.append('location: zona horaria desconocida (%r)' % (location,))

    enabled = raw.get('enabled', False)
    if not isinstance(enabled, (bool, int)) or enabled not in (0, 1):
        errors.append('enabled: debe ser booleano (%r)' % (enabled,))

    channel = raw.get('channel', CHANNEL_EMAIL)
    if channel not in CHANNELS:
        errors.append('channel: canal desconocido (%r)' % (channel,))

    mode = raw.get('rollout_mode', ROLLOUT_ALLOWLIST)
    if mode not in ROLLOUT_MODES:
        errors.append('rollout_mode: modo desconocido (%r)' % (mode,))

    percent = raw.get('rollout_percent', 0)
    if not _is_int(percent) or not 0 <= percent <= 100:
        errors.append('rollout_percent: debe estar entre 0 y 100 (%r)' % (percent,))

    hours = raw.get('hours_before', DEFAULT_HOURS_BEFORE)
    if not _is_int(hours) or hours <= 0:
        errors.append('hours_before: debe ser un entero positivo (%r)' % (hours,))

    minutes = raw.get('min_minutes', DEFAULT_MIN_MINUTES)
    if not _is_int(minutes) or minutes < 0:
        errors.append('min_minutes: no puede ser negativo (%r)' % (minutes,))

    start = raw.get('quiet_start', DEFAULT_QUIET_START)
    end = raw.get('quiet_end', DEFAULT_QUIET_END)
    if (start is None) != (end is None):
        errors.append('quiet_start/quiet_end: o los dos o ninguno')
    elif start is not None:
        if not isinstance(start, datetime.time) or not isinstance(end, datetime.time):
            errors.append('quiet_start/quiet_end: deben ser horas')
        elif start == end:
            errors.append('quiet_start/quiet_end: la franja no puede tener duración cero')

    buttons_raw = raw.get('buttons', BUTTON_CANCEL)
    buttons = tuple(b.strip() for b in buttons_raw.split(',')) if isinstance(buttons_raw, str) else ()
    if not buttons or BUTTON_CANCEL not in buttons or any(b not in (BUTTON_CANCEL, BUTTON_UPDATE) for b in buttons):
        errors.append('buttons: debe ser "cancel" o "cancel,update" (%r)' % (buttons_raw,))

    activated_at = raw.get('activated_at')
    if activated_at is not None and not isinstance(activated_at, datetime.datetime):
        errors.append('activated_at: debe ser fecha y hora o NULL')

    if errors:
        return None, errors
    return ReminderSettings(
        location=location, enabled=bool(enabled), activated_at=activated_at, channel=channel, rollout_mode=mode,
        rollout_percent=percent, hours_before=hours, quiet_start=start, quiet_end=end, min_minutes=minutes,
        buttons=buttons), []


# --------------------------------------------------------------------------------------------------------------------
# Tiempo: hora de envío, franja de silencio y mínimo
# --------------------------------------------------------------------------------------------------------------------

def _tz(location):
    return pytz.timezone(location)


def _wall(date, time, location):
    """Hora de reloj `time` del día `date` en la zona del local, como datetime consciente de zona."""
    return naiveToAware(datetime.datetime.combine(date, time), location)


def is_quiet(moment: datetime.datetime, quiet_start, quiet_end, location) -> bool:
    """True si `moment` cae en la franja de silencio. `None` = sin franja. Inicio incluido, final excluido."""
    if quiet_start is None or quiet_end is None:
        return False
    local = moment.astimezone(_tz(location)).time()
    if quiet_start < quiet_end:
        return quiet_start <= local < quiet_end
    return local >= quiet_start or local < quiet_end  # cruza medianoche


def adjust_to_quiet(moment: datetime.datetime, quiet_start, quiet_end, location) -> datetime.datetime:
    """Si `moment` cae en silencio, lo **adelanta** al inicio de esa franja; si no, lo deja igual. Nunca retrasa."""
    if not is_quiet(moment, quiet_start, quiet_end, location):
        return moment
    local = moment.astimezone(_tz(location))
    start = _wall(local.date(), quiet_start, location)
    if start > moment:
        start = _wall(local.date() - datetime.timedelta(days=1), quiet_start, location)
    return start


def quiet_end_after(moment: datetime.datetime, quiet_start, quiet_end, location) -> datetime.datetime:
    """Primer instante `>= moment` fuera de la franja de silencio (el propio `moment` si ya está fuera)."""
    if not is_quiet(moment, quiet_start, quiet_end, location):
        return moment
    local = moment.astimezone(_tz(location))
    end = _wall(local.date(), quiet_end, location)
    if end <= moment:
        end = _wall(local.date() + datetime.timedelta(days=1), quiet_end, location)
    return end


def compute_send_at(datetime_init: datetime.datetime, settings: ReminderSettings) -> datetime.datetime:
    """Hora objetivo de envío: `reminder_hours_before` horas reales antes de la cita, adelantada si cae en silencio."""
    appointment = naiveToAware(datetime_init, settings.location)
    target = (appointment.astimezone(pytz.utc) - datetime.timedelta(hours=settings.hours_before)) \
        .astimezone(_tz(settings.location))
    return adjust_to_quiet(target, settings.quiet_start, settings.quiet_end, settings.location)


def compute_due_at(datetime_init, datetime_created, settings: ReminderSettings) -> datetime.datetime:
    """Cuándo vence el recordatorio: `max(send_at, datetime_created)` (una reserva tardía vence al crearse)."""
    created = naiveToAware(datetime_created, settings.location)
    return max(compute_send_at(datetime_init, settings), created)


def minutes_left(datetime_init: datetime.datetime, now: datetime.datetime, location) -> float:
    """Minutos que faltan para la cita (negativo si ya pasó)."""
    return (naiveToAware(datetime_init, location) - now).total_seconds() / 60


def is_too_late(datetime_init, now, settings: ReminderSettings) -> bool:
    """True si faltan menos de `reminder_min_minutes` para la cita (con exactamente el mínimo, aún se envía)."""
    return minutes_left(datetime_init, now, settings.location) < settings.min_minutes


def can_send_now(now: datetime.datetime, settings: ReminderSettings) -> bool:
    """El barrido no envía nada durante la franja de silencio."""
    return not is_quiet(now, settings.quiet_start, settings.quiet_end, settings.location)


# --------------------------------------------------------------------------------------------------------------------
# Consentimiento
# --------------------------------------------------------------------------------------------------------------------

def booking_opt_in_from_payload(value) -> bool:
    """`reminder_opt_in` del POST de la reserva: solo `True` explícito vale; ausente o cualquier otra cosa = `False`."""
    return value is True


def apply_consent_decision(client: ClientInfo, new_opt_in: bool) -> ClientInfo:
    """Aplica la decisión de una reserva a la preferencia del cliente.

    La última decisión explícita gana, salvo el bloqueo: un cliente bloqueado sigue bloqueado y sin aceptar aunque una
    casilla premarcada diga que sí; el bloqueo solo se levanta de forma explícita (no es cosa de esta función).
    """
    if client.blocked:
        return ClientInfo(opt_in=False, blocked=True, opt_in_text_version=client.opt_in_text_version)
    return ClientInfo(opt_in=bool(new_opt_in), blocked=False, opt_in_text_version=client.opt_in_text_version)


def has_consent(booking: BookingInfo, client: ClientInfo) -> Optional[str]:
    """None si hay consentimiento; si no, el motivo (reserva sin aceptar, cliente que rechazó o bloqueado)."""
    if not booking.opt_in:
        return NOT_ELIGIBLE_BOOKING_OPT_OUT
    if client.blocked:
        return NOT_ELIGIBLE_BLOCKED
    if client.opt_in is False:
        return NOT_ELIGIBLE_CLIENT_OPT_OUT
    return None


# --------------------------------------------------------------------------------------------------------------------
# Rollout y canal
# --------------------------------------------------------------------------------------------------------------------

def is_enrolled(settings: ReminderSettings, channel: str, enrolled_channels) -> bool:
    """En modo `all` no se exige inscripción; en `allowlist` y `percent` el cliente debe estar inscrito en el canal."""
    return settings.rollout_mode == ROLLOUT_ALL or channel in enrolled_channels


def _has_destination(channel, booking: BookingInfo):
    return bool(booking.email) if channel == CHANNEL_EMAIL else bool(booking.phone)


def resolve_channel(settings: ReminderSettings, booking: BookingInfo, client: ClientInfo,
                    enrolled_channels) -> Optional[str]:
    """Canal efectivo de un cliente, o `None` si no hay forma de avisarle.

    WhatsApp solo si el local está en `whatsapp`, el cliente está inscrito en WhatsApp, aceptó de forma explícita (con
    la versión del texto mostrado) y hay un teléfono válido. Si no, email si está inscrito en email y tiene email.
    """
    if (settings.channel == CHANNEL_WHATSAPP
            and is_enrolled(settings, CHANNEL_WHATSAPP, enrolled_channels)
            and client.opt_in is True and client.opt_in_text_version
            and _has_destination(CHANNEL_WHATSAPP, booking)):
        return CHANNEL_WHATSAPP
    if is_enrolled(settings, CHANNEL_EMAIL, enrolled_channels) and _has_destination(CHANNEL_EMAIL, booking):
        return CHANNEL_EMAIL
    return None


# --------------------------------------------------------------------------------------------------------------------
# Elegibilidad y revalidación
# --------------------------------------------------------------------------------------------------------------------

def eligibility_reason(booking: BookingInfo, client: ClientInfo, settings: ReminderSettings,
                       now: datetime.datetime, system_enabled: bool, enrolled_channels) -> Optional[str]:
    """None si la reserva es elegible; si no, el primer motivo que la descarta (de más barato a más caro)."""
    if not system_enabled:
        return NOT_ELIGIBLE_SYSTEM_DISABLED
    if not settings.enabled:
        return NOT_ELIGIBLE_DISABLED
    if booking.status != CONFIRMED_STATUS:
        return NOT_ELIGIBLE_NOT_CONFIRMED
    if naiveToAware(booking.datetime_init, settings.location) <= now:
        return NOT_ELIGIBLE_PAST
    consent = has_consent(booking, client)
    if consent:
        return consent
    if settings.activated_at is None:
        return NOT_ELIGIBLE_NOT_ACTIVATED
    if compute_due_at(booking.datetime_init, booking.datetime_created, settings) \
            < naiveToAware(settings.activated_at, settings.location):
        return NOT_ELIGIBLE_BEFORE_ACTIVATION
    if not any(is_enrolled(settings, c, enrolled_channels) for c in CHANNELS):
        return NOT_ELIGIBLE_NOT_ENROLLED
    if resolve_channel(settings, booking, client, enrolled_channels) is None:
        return NOT_ELIGIBLE_NO_DESTINATION
    return None


def is_eligible(booking, client, settings, now, system_enabled, enrolled_channels) -> bool:
    """True si la reserva debe recibir recordatorio (ver `eligibility_reason`)."""
    return eligibility_reason(booking, client, settings, now, system_enabled, enrolled_channels) is None


def should_skip(booking: BookingInfo, client: ClientInfo, appointment_start: datetime.datetime, channel: str,
                now: datetime.datetime, settings: ReminderSettings) -> Optional[str]:
    """Revalidación justo antes de enviar: devuelve el motivo de `skipped`, o `None` si se puede enviar.

    `appointment_start` es la hora de la cita con la que se creó la fila `reminder`.
    """
    if booking.status != CONFIRMED_STATUS:
        return SKIP_CANCELLED
    if booking.datetime_init != appointment_start:
        return SKIP_MOVED
    if not _has_destination(channel, booking):
        return SKIP_NO_CONTACT
    if has_consent(booking, client):
        return SKIP_OPTED_OUT
    if is_too_late(booking.datetime_init, now, settings):
        return SKIP_TOO_LATE
    return None


def visible_buttons(settings: ReminderSettings) -> Tuple[str, ...]:
    """Botones que lleva el mensaje según `reminder_buttons` (siempre empieza por cancelar)."""
    return settings.buttons
