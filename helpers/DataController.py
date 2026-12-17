import calendar
import globals
from datetime import datetime, timedelta
from globals import DATE_GET, DATETIME_END_GET, DATETIME_INIT_GET, DAYS_GET, FORMAT_GET
from helpers.error.DataError.DateRangeTooLargeException import DateRangeTooLargeException
from helpers.error.DataError.UnspecifedDateException import UnspecifedDateException

DEFAULT_FORMAT = '%Y-%m-%d %H:%M:%S'
DEFAULT_FORMAT_DATA = '%Y-%m-%d'

def getDataRequest(request, date_search = True, datetime_init_end_search = True, field_date = DATE_GET, field_datetime_init = DATETIME_INIT_GET, field_datetime_end = DATETIME_END_GET, field_format = FORMAT_GET):
    date = request.args.get(field_date, None)
    datetime_init = request.args.get(field_datetime_init, None)
    datetime_end = request.args.get(field_datetime_end, None)
    
    try:
        if date and date_search:
            format = request.args.get(field_format, DEFAULT_FORMAT_DATA)
            date = datetime.strptime(date, format)
            datetime_init = datetime.combine(date, datetime.min.time())
            datetime_end = datetime.combine(date, datetime.max.time())
        elif datetime_init and datetime_end and datetime_init_end_search:
            format = request.args.get(field_format, DEFAULT_FORMAT)
            datetime_init = datetime.strptime(datetime_init, format)
            datetime_end = datetime.strptime(datetime_end, format)
        else:
            raise UnspecifedDateException()
    except (ValueError, OverflowError):  # OverflowError: p. ej. `date=9999-12-31` más `days`
        raise ValueError('Invalid date format.')
        
    return datetime_init, datetime_end
    
def limitRange(datetime_init, datetime_end, max_days=None):
    """Rango máximo de una lectura pública (`PUBLIC_BOOKING_RANGE_MAX_DAYS` por defecto, leído en cada llamada; <= 0 lo desactiva): una petición no puede forzar
    una consulta sobre años de reservas."""
    if max_days is None:
        max_days = globals.PUBLIC_BOOKING_RANGE_MAX_DAYS
    if max_days and max_days > 0 and (datetime_end - datetime_init) > timedelta(days=max_days):
        raise DateRangeTooLargeException(f'The date range cannot exceed {max_days} days.')
    return datetime_init, datetime_end


def parseDays(value, default=7, maximum=31):
    """`days` de la vista semanal: entero de 1 a `maximum` (`request.args` lo entrega como texto; antes un `days` explícito daba un 500)."""
    try:
        days = int(value) if value is not None else default
    except (TypeError, ValueError):
        raise ValueError('Invalid days.')
    if not 1 <= days <= maximum:
        raise ValueError('Invalid days.')
    return days


def getWeekDataRequest(request, field_date = DATE_GET, field_format = FORMAT_GET, field_days = DAYS_GET):
    
    date = request.args.get(field_date, None)
    format = request.args.get(field_format, DEFAULT_FORMAT_DATA)
    days = parseDays(request.args.get(field_days, None))
    
    datetime_init = None
    datetime_end = None
    
    try:
        if date:
            date = datetime.strptime(date, format)
            week_day = date.weekday()
            date = date - timedelta(days=week_day)
            datetime_init = datetime.combine(date, datetime.min.time())
            datetime_end = datetime.combine(date, datetime.max.time()) + timedelta(days=days)
        else:
            raise UnspecifedDateException()
    except (ValueError, OverflowError):  # OverflowError: p. ej. `date=9999-12-31` más `days`
        raise ValueError('Invalid date format.')
    
    return datetime_init, datetime_end


def getMonthDataRequest(request, field_date = DATE_GET, field_format = FORMAT_GET, field_days = DAYS_GET):
    
    date = request.args.get(field_date, None)
    format = request.args.get(field_format, DEFAULT_FORMAT_DATA)
    days = request.args.get(field_days, 7)
    
    datetime_init = None
    datetime_end = None
    
    try:
        if date:
            date = datetime.strptime(date, format)
            first_day_of_month = date.replace(day=1)
            last_day = calendar.monthrange(first_day_of_month.year, first_day_of_month.month)[1]
            last_day_of_month = first_day_of_month.replace(day=last_day, hour=23, minute=59, second=59)

            datetime_init = first_day_of_month
            datetime_end = last_day_of_month
        else:
            raise UnspecifedDateException()
    except (ValueError, OverflowError):  # OverflowError: p. ej. `date=9999-12-31` más `days`
        raise ValueError('Invalid date format.')
    
    return datetime_init, datetime_end