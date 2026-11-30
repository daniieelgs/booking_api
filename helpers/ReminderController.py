"""Reglas de negocio del recordatorio de reserva (funciones puras).

Sin BD, sin Redis, sin Celery: todo entra por parámetros y sale por el valor devuelto, así se puede testear a fondo.
Los `datetime` de la BD son ingenuos y significan hora de reloj en la zona del local (`LocalModel.location`); aquí se
localizan con `naiveToAware` y se comparan con un `now` consciente de zona (`DatetimeHelper.now(location)`).

Convenciones:
- Las horas de antelación son horas **reales** transcurridas (se resta en UTC y se vuelve a la zona del local), así que
  un cambio de hora de verano/invierno de por medio no desplaza el instante por una hora de reloj ingenua.
- La franja de silencio incluye su inicio y excluye su final (21:00 está dentro; 08:00 ya no).
- El bloqueo (baja) es **por destino y canal**, no por cliente: un email bloqueado solo corta el recordatorio por
  email y un teléfono bloqueado solo corta el de WhatsApp. Quien se da de baja por un canal no deja de recibir por el otro
  (el email del formulario puede ser de una persona y el teléfono de otra).
- Un teléfono **excluido** (`ClientInfo.excluded`: de prueba, del salón o de relleno) no representa a un cliente: no se
  inscribe en los modos por lista y por porcentaje, no recibe WhatsApp y su consentimiento se mira solo por reserva. El
  email sigue igual cuando el local está en modo `all`. No es una baja: las bajas son decisiones del cliente.
- Ninguna función escribe ni lee estado: el barrido (`reminder_sweep`) y la tarea de envío usan estas reglas.
"""
import datetime
from dataclasses import dataclass, replace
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

# Motivos de `skipped` al revalidar justo antes de enviar.
SKIP_TOO_LATE = 'too_late'
SKIP_CANCELLED = 'cancelled'
SKIP_MOVED = 'moved'
SKIP_NO_CONTACT = 'no_contact'
SKIP_OPTED_OUT = 'opted_out'
SKIP_BLOCKED = 'blocked'  # el destino del canal está bloqueado (baja)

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
# Texto de la casilla de consentimiento si el local no configura otro (`local_reminder_settings.consent_text`).
DEFAULT_CONSENT_TEXT = 'Quiero recibir recordatorios de mi cita.'
CONSENT_TEXT_MAX_LENGTH = 255
UNSUBSCRIBE_LINK_MAX_LENGTH = 255
BOOKING_TOKEN_PLACEHOLDER = '{booking_token}'  # marcador del token en los enlaces del correo (como `cancel_link`)
# Franja de silencio que se recomienda al activar un local (el runbook la inserta en `local_reminder_quiet_hours`).
SUGGESTED_QUIET_START = datetime.time(21, 0)
SUGGESTED_QUIET_END = datetime.time(8, 0)


@dataclass(frozen=True)
class ReminderSettings:
    """Ajustes de recordatorio de un local ya validados."""
    location: str
    enabled: bool = False
    activated_at: Optional[datetime.datetime] = None  # ingenuo y en UTC (instante absoluto); lo gestiona el sistema
    channel: str = CHANNEL_EMAIL
    rollout_mode: str = ROLLOUT_ALLOWLIST
    rollout_percent: int = 0
    hours_before: int = DEFAULT_HOURS_BEFORE
    quiet_start: Optional[datetime.time] = None  # sin fila de franja en la BD = sin franja
    quiet_end: Optional[datetime.time] = None
    min_minutes: int = DEFAULT_MIN_MINUTES
    consent_text: str = DEFAULT_CONSENT_TEXT  # texto de la casilla; se envía al frontend y se copia en cada consentimiento
    unsubscribe_link: Optional[str] = None  # enlace de baja del email con `{booking_token}`; NULL = el correo sale sin enlace de baja


@dataclass(frozen=True)
class BookingInfo:
    """Lo mínimo de una reserva que necesitan las reglas."""
    status: str
    datetime_init: datetime.datetime  # ingenuo, hora local
    datetime_created: datetime.datetime  # ingenuo, hora de reloj del local (ver `booking_created_local`: en la BD viene en hora del servidor)
    opt_in: bool = False  # `booking.reminder_opt_in`: por defecto no acepta
    email: Optional[str] = None
    phone: Optional[str] = None  # teléfono normalizado válido para WhatsApp, si lo hay


@dataclass(frozen=True)
class ClientInfo:
    """Preferencia vigente del cliente (tabla `client`); `None` en `opt_in` = sin respuesta.

    `email_blocked` y `phone_blocked` dicen si el email o el teléfono **de esta reserva** están en las tablas de
    destinos bloqueados del local (el llamador los consulta por lotes). No son una propiedad del cliente.
    """
    opt_in: Optional[bool] = None
    opt_in_text: Optional[str] = None  # texto de la casilla que vio al decidir (`reminder_consent.consent_text`)
    email_blocked: bool = False
    phone_blocked: bool = False
    excluded: bool = False  # el teléfono de esta reserva está en la lista de excluidos del local (no es un cliente real)


# --------------------------------------------------------------------------------------------------------------------
# Validación de ajustes
# --------------------------------------------------------------------------------------------------------------------

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_settings(raw: Mapping) -> Tuple[Optional[ReminderSettings], Sequence[str]]:
    """Valida los ajustes de un local tal como salen de la BD.

    Devuelve `(ajustes, [])` si son válidos o `(None, errores)` si no: el llamador debe tratar el local como apagado y
    registrar los errores. Las claves ausentes toman su valor por defecto (sin franja de silencio, sin marca de
    activación, texto de consentimiento por defecto); `location` es obligatoria. Quien llama monta `raw` con las tablas
    `local_reminder_settings`, `local_reminder_quiet_hours` y `local_reminder_activation`.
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

    start = raw.get('quiet_start')
    end = raw.get('quiet_end')
    if (start is None) != (end is None):
        errors.append('quiet_start/quiet_end: o los dos o ninguno')
    elif start is not None:
        if not isinstance(start, datetime.time) or not isinstance(end, datetime.time):
            errors.append('quiet_start/quiet_end: deben ser horas')
        elif start == end:
            errors.append('quiet_start/quiet_end: la franja no puede tener duración cero')

    consent_text = raw.get('consent_text', DEFAULT_CONSENT_TEXT)
    if not isinstance(consent_text, str) or not consent_text.strip() or len(consent_text) > CONSENT_TEXT_MAX_LENGTH:
        errors.append('consent_text: texto no vacío de hasta %d caracteres' % CONSENT_TEXT_MAX_LENGTH)

    unsubscribe_link = raw.get('unsubscribe_link')
    if unsubscribe_link is not None and (not isinstance(unsubscribe_link, str)
                                         or len(unsubscribe_link) > UNSUBSCRIBE_LINK_MAX_LENGTH):
        errors.append('unsubscribe_link: texto de hasta %d caracteres o NULL' % UNSUBSCRIBE_LINK_MAX_LENGTH)
    elif unsubscribe_link is not None and not (unsubscribe_link.startswith(('http://', 'https://'))
                                               and BOOKING_TOKEN_PLACEHOLDER in unsubscribe_link):
        errors.append('unsubscribe_link: debe ser una URL http(s) que contenga %s (o NULL)' % BOOKING_TOKEN_PLACEHOLDER)

    activated_at = raw.get('activated_at')
    if activated_at is not None and not isinstance(activated_at, datetime.datetime):
        errors.append('activated_at: debe ser fecha y hora o NULL')

    if errors:
        return None, errors
    return ReminderSettings(
        location=location, enabled=bool(enabled), activated_at=activated_at, channel=channel, rollout_mode=mode,
        rollout_percent=percent, hours_before=hours, quiet_start=start, quiet_end=end, min_minutes=minutes,
        consent_text=consent_text, unsubscribe_link=unsubscribe_link), []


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


def booking_created_local(created: Optional[datetime.datetime], fallback: datetime.datetime, location: str,
                          database_timezone: Optional[str] = None) -> datetime.datetime:
    """`booking.datetime_created` como hora de reloj de la zona del local (lo que esperan las reglas).

    En la BD real no es UTC: un trigger (`before_insert_booking`) lo sustituye por `NOW()`, la hora de reloj del **servidor de BD**
    (`DATABASE_TIMEZONE`, Madrid en producción). Se interpreta en esa zona y se pasa a la del local. Sin fecha de creación (la columna
    admite NULL) se usa `fallback` (la cita), que ya es hora de reloj local, sin conversión.
    """
    if created is None:
        return fallback
    import globals as app_globals
    zone = pytz.timezone(database_timezone or app_globals.DATABASE_TIMEZONE)
    return zone.localize(created).astimezone(pytz.timezone(location)).replace(tzinfo=None)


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
    """Aplica la decisión de una reserva a la preferencia del cliente: la última decisión explícita gana.

    Los bloqueos no pasan por aquí: viven en las tablas de destinos bloqueados y una casilla marcada nunca los levanta.
    """
    return replace(client, opt_in=bool(new_opt_in))


def has_consent(booking: BookingInfo, client: ClientInfo) -> Optional[str]:
    """None si hay consentimiento; si no, el motivo (reserva sin aceptar o cliente que rechazó)."""
    if not booking.opt_in:
        return NOT_ELIGIBLE_BOOKING_OPT_OUT
    if client.opt_in is False and not client.excluded:  # en un teléfono excluido la "decisión del cliente" mezcla a personas distintas
        return NOT_ELIGIBLE_CLIENT_OPT_OUT
    return None


def is_blocked(channel: str, client: ClientInfo) -> bool:
    """True si el destino de ese canal (email o teléfono) está bloqueado. No afecta al otro canal."""
    return client.email_blocked if channel == CHANNEL_EMAIL else client.phone_blocked


# --------------------------------------------------------------------------------------------------------------------
# Rollout y canal
# --------------------------------------------------------------------------------------------------------------------

def is_enrolled(settings: ReminderSettings, channel: str, enrolled_channels) -> bool:
    """En modo `all` no se exige inscripción; en `allowlist` y `percent` el cliente debe estar inscrito en el canal."""
    return settings.rollout_mode == ROLLOUT_ALL or channel in enrolled_channels


def effective_enrollment(client: ClientInfo, enrolled_channels):
    """Las inscripciones que cuentan: un teléfono excluido no cuenta como cliente, así que no está inscrito en nada."""
    return () if client.excluded else enrolled_channels


def _has_destination(channel, booking: BookingInfo):
    return bool(booking.email) if channel == CHANNEL_EMAIL else bool(booking.phone)


def _usable(channel, booking: BookingInfo, client: ClientInfo):
    """Hay destino y no está bloqueado."""
    return _has_destination(channel, booking) and not is_blocked(channel, client)


def resolve_channel(settings: ReminderSettings, booking: BookingInfo, client: ClientInfo,
                    enrolled_channels) -> Optional[str]:
    """Canal efectivo de un cliente, o `None` si no hay forma de avisarle.

    WhatsApp solo si el local está en `whatsapp`, el cliente está inscrito en WhatsApp, aceptó de forma explícita (con
    el texto mostrado) y hay un teléfono válido y no bloqueado. Si no, email si está inscrito en email y
    tiene un email no bloqueado. Un bloqueo en un canal no impide el otro. Un teléfono excluido nunca recibe WhatsApp.
    """
    enrolled_channels = effective_enrollment(client, enrolled_channels)
    if (settings.channel == CHANNEL_WHATSAPP
            and not client.excluded
            and is_enrolled(settings, CHANNEL_WHATSAPP, enrolled_channels)
            and client.opt_in is True and client.opt_in_text
            and _usable(CHANNEL_WHATSAPP, booking, client)):
        return CHANNEL_WHATSAPP
    if is_enrolled(settings, CHANNEL_EMAIL, enrolled_channels) and _usable(CHANNEL_EMAIL, booking, client):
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
            < pytz.utc.localize(settings.activated_at):
        return NOT_ELIGIBLE_BEFORE_ACTIVATION
    if not any(is_enrolled(settings, c, effective_enrollment(client, enrolled_channels)) for c in CHANNELS):
        return NOT_ELIGIBLE_NOT_ENROLLED
    if resolve_channel(settings, booking, client, enrolled_channels) is None:
        # sin canal usable: bloqueado si había destino pero está bloqueado, si no, sin destino
        if any(_has_destination(c, booking) and is_blocked(c, client) for c in CHANNELS):
            return NOT_ELIGIBLE_BLOCKED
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
    if is_blocked(channel, client):
        return SKIP_BLOCKED
    if client.excluded and (channel == CHANNEL_WHATSAPP or settings.rollout_mode != ROLLOUT_ALL):
        return SKIP_BLOCKED  # excluido: sin WhatsApp y, fuera del modo `all`, sin inscripción (como si no fuera cliente)
    if is_too_late(booking.datetime_init, now, settings):
        return SKIP_TOO_LATE
    return None

