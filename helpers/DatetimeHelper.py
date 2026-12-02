

import datetime

import pytz

from globals import DEFAULT_LOCATION_TIME

DATETIME_NOW = -1

# TIMEZONE CONVENTION: every `datetime` stored in the database (bookings, closed days, timetables, SMTP reset
# dates...) is naive and means WALL-CLOCK TIME IN THE LOCAL'S OWN TIMEZONE (`LocalModel.location`). To compare
# it with the present or with another instant, localize it with naiveToAware(value, local.location) and use
# now(local.location). DEFAULT_LOCATION_TIME is only a fallback when no local is available.
# Absolute instants (JWT `exp`, timestamps) must be converted with an explicit timezone (UTC), never with the
# server's own timezone.


def now(location=DEFAULT_LOCATION_TIME):
    timezone = pytz.timezone(location)
    return datetime.datetime.now(timezone)

def naiveToAware(datetime, timezone=DEFAULT_LOCATION_TIME):
    timezone = pytz.timezone(timezone)
    return timezone.localize(datetime)

def isAware(dt):
    return dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None

# Nombres en español fijos: `strftime('%A')` depende del idioma del contenedor y podría salir en inglés (#191).
WEEKDAYS_ES = ('lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo')
MONTHS_ES = ('enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre')

def longDateEs(value):
    """`lunes, 28 de julio` (día de la semana, día y mes en español; sin año)."""
    return f'{WEEKDAYS_ES[value.weekday()]}, {value.day} de {MONTHS_ES[value.month - 1]}'

def relativeDayEs(value, today):
    """`hoy`, `mañana` o `el lunes`: el día de `value` respecto a `today` (ambos fechas del reloj del local).

    Cualquier otro día, también una cita ya pasada, se nombra por su día de la semana.
    """
    days = (value - today).days
    if days == 0:
        return 'hoy'
    if days == 1:
        return 'mañana'
    return f'el {WEEKDAYS_ES[value.weekday()]}'