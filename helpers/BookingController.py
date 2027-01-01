

from operator import or_
import random
from sqlite3 import OperationalError
import time

import pytz
import redis
from db import addAndCommit, addAndFlush, beginSession, db, deleteAndCommit, new_session, rollback
from db import commit as db_commit, flush as db_flush
from globals import ABSENT_STATUS, CANCELLED_STATUS, CONFIRMED_STATUS, DONE_STATUS, MAX_TIMEOUT_WAIT_BOOKING, PENDING_STATUS, SERVER_NAME, USER_ROLE, WEEK_DAYS, is_redis_test_mode, log
from helpers.Database import create_redis_connection, delete_key_value_cache, get_key_value_cache, register_key_value_cache
from helpers.DatetimeHelper import DATETIME_NOW, naiveToAware, now
from helpers.ReminderConsentController import sync_booking_client
from helpers.TimetableController import getTimetable
from helpers.closed import getClosedDays
from helpers.error.ClosedDaysError.ClosedDayException import ClosedDayException
from sqlalchemy import and_
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import SQLAlchemyError
from helpers.error.BookingError.AlredyBookingException import AlredyBookingExceptionException
from helpers.error.BookingError.BookingNotFoundError import BookingNotFoundException
from helpers.error.BookingError.BookingsConflictException import BookingsConflictException
from helpers.error.BookingError.BookingStatusChangedException import BookingStatusChangedException
from helpers.error.BookingError.LocalUnavailableException import LocalUnavailableException
from helpers.error.DataError.PastDateException import PastDateException
from helpers.error.BookingError.WorkerUnavailable import WorkerUnavailableException
from helpers.error.BookingError.WrongServiceWorkGroupException import WrongServiceWorkGroupException
from helpers.error.BookingError.WrongWorkerWorkGroupException import WrongWorkerWorkGroupException
from helpers.error.LocalError.LocalNotFoundException import LocalNotFoundException
from helpers.error.LocalError.LocalOverloadedException import LocalOverloadedException
from helpers.error.ModelNotFoundException import ModelNotFoundException
from helpers.error.SecurityError.InvalidTokenException import InvalidTokenException
from helpers.error.SecurityError.NoTokenProvidedException import NoTokenProvidedException
from helpers.error.SecurityError.TokenNotFound import TokenNotFoundException
from helpers.error.ServiceError.ServiceNotFoundException import ServiceNotFoundException
from helpers.error.StatusError.StatusNotFoundException import StatusNotFoundException
from helpers.error.WeekdayError.WeekdayNotFoundException import WeekdayNotFoundException
from helpers.error.WorkerError.WorkerNotFoundException import WorkerNotFoundException
from helpers.security import decodeToken, generateUUID
from models.booking import BookingModel
from models.local import LocalModel
from models.service import ServiceModel
from models.session_token import SessionTokenModel
from models.booking_origin import ORIGIN_WEB, ORIGIN_WORKER
from models.booking_staff_creation import BookingStaffCreationModel
from models.status import StatusModel
from models.weekday import WeekdayModel
from models.work_group import WorkGroupModel

from datetime import datetime, timedelta

from models.worker import WorkerModel

def getBookingsQuery(local_id, datetime_init = None, datetime_end = None):
    work_group = WorkGroupModel.query.filter_by(local_id=local_id).all()
    workers = [wg.workers.all() for wg in work_group]
    worker_ids = set([worker.id for worker_list in workers for worker in worker_list])
    
    query = BookingModel.query.filter(BookingModel.worker_id.in_(worker_ids))
    
    if datetime_init and datetime_end:
        query = query.filter(and_(BookingModel.datetime_end > datetime_init, 
                                  BookingModel.datetime_init < datetime_end))
    elif datetime_init:
        query = query.filter(BookingModel.datetime_end > datetime_init)
    
    return query

def getBookings(local_id, datetime_init, datetime_end, status = None, worker_id = None, service_id = None, work_group_id = None, client_filter = None, lock = True, _uuid = None):

    local = LocalModel.query.get(local_id)
    
    if not local:
        raise LocalNotFoundException(id = local_id)
    
    if datetime_init == DATETIME_NOW:
        datetime_init = now(local.location)
    
    bookings_query = getBookingsQuery(local_id, datetime_init=datetime_init, datetime_end=datetime_end)

    # Servicios (y el precio de cada línea) de todas las reservas en UNA consulta (selectin) cada uno, en vez de una por reserva: un mes con ~500 reservas pasó de ~950 consultas a unas 10
    bookings_query = bookings_query.options(selectinload(BookingModel.services), selectinload(BookingModel.booked_lines))

    status_ids = [StatusModel.query.filter(StatusModel.status == s).first().id for s in status] if status else None

    if status_ids:
        bookings_query = bookings_query.filter(BookingModel.status_id.in_(status_ids))
        
    if worker_id:
        bookings_query = bookings_query.filter(BookingModel.worker_id == worker_id)
        
    if service_id:
        bookings_query = bookings_query.filter(BookingModel.services.any(ServiceModel.id == service_id))
        
    if client_filter:
        if client_filter['name']: bookings_query = bookings_query.filter(or_(BookingModel.client_name.ilike(f'%{client_filter["name"]}%'), BookingModel.client_name.ilike(f'%{client_filter["name"].strip().title()}%')))
        if client_filter['email']: bookings_query = bookings_query.filter(BookingModel.client_email.ilike(f'%{client_filter["email"]}%'))
        if client_filter['tlf']: bookings_query = bookings_query.filter(BookingModel.client_tlf.ilike(f'%{client_filter["tlf"]}%'))
        
    if work_group_id:
        return [booking for booking in bookings_query.all() if booking.work_group_id == work_group_id]

    # FOR UPDATE solo si quien llama va a escribir despues (comprobar solapes antes de insertar). En las lecturas bloquea
    # muchas filas (`booking` no tiene indice por fecha) y las peticiones se atascan entre si: deadlocks y timeouts (#194).
    if lock:
        bookings_query = bookings_query.with_for_update()
    bookings = list(bookings_query.all())
    
    done_status = StatusModel.query.filter_by(status=DONE_STATUS).first()
    
    remove_bookings = []
    
    for booking in bookings:
        # Solo las confirmadas y las pendientes pasan solas a «hecha»: una cancelada o una ausente conservan su estado (#249)
        if naiveToAware(booking.datetime_end, local.location) < now(local.location) and booking.status.status in (CONFIRMED_STATUS, PENDING_STATUS):
            
            log(f"Setting done status booking '{booking.id}'", uuid=_uuid, event='booking.done', booking_id=booking.id)
            
            booking.status = done_status
            try:
                addAndCommit(booking)
            except SQLAlchemyError as e:
                rollback()
                raise e
            
            if status_ids and done_status.id not in status_ids:
                remove_bookings.append(booking)
                
    for booking in remove_bookings:
        bookings.remove(booking)
    
    return bookings

def getBookingBySession(token):
    
    if not token:
        raise NoTokenProvidedException()
    
    decoded = decodeToken(token)
        
    token_id = decoded['token']
    booking_id = decoded['sub']
    exp = decoded['exp'] if 'exp' in decoded else 0
    exp_date = datetime.fromtimestamp(exp, tz=pytz.utc)
    
    token = SessionTokenModel.query.get(token_id)
    
    if not token:
        raise TokenNotFoundException('Session token not found.')
    
    if token.jti != decoded['jti'] or token.user_session.user != USER_ROLE:
        raise InvalidTokenException()
    
    local = LocalModel.query.get(token.local_id)
    
    if not local:
        raise InvalidTokenException()
    
    if exp_date < now(local.location):
        try:
            deleteAndCommit(token)
        except SQLAlchemyError as e:
            rollback()
            raise e  
        
        raise InvalidTokenException('The session token has expired.')    
    
    booking = BookingModel.query.get(booking_id)
    
    if not booking:
        raise BookingNotFoundException(id=booking_id)
    
    if booking.local_id != token.local_id:
        raise InvalidTokenException()
    
    return booking

def searchWorkerBookings(local_id, datetime_init, datetime_end, workers, booking_id):
    workers = list(workers)
    
    random.shuffle(workers)
    
    for worker in workers:
        bookings = getBookings(local_id, datetime_init, datetime_end, status=[CONFIRMED_STATUS, PENDING_STATUS], worker_id=worker.id)
        if bookings and (booking_id is None or len(bookings) > 1 or bookings[0].id != booking_id):
            continue
        
        return worker.id
    
    return None

def deserializeBooking(booking):
    return {
        'worker_id': booking.worker_id,
        'services_ids': [service.id for service in booking.services],
        'datetime_init': booking.datetime_init,
        'status_id': booking.status_id,
        'client_name': booking.client_name,
        'client_tlf': booking.client_tlf,
        'comment': booking.comment,
        'client_email': booking.client_email,
        'status': booking.status.status
    }

def perform_atomic_booking(redis_connection, local_id, date, exp = MAX_TIMEOUT_WAIT_BOOKING, uuid = None):
    
    with redis_connection.pipeline() as pipe:

        try:
            pipe.watch(local_id)
            current_value = pipe.get(local_id)
            current_value = current_value.decode('utf-8') if current_value else ""
            
            log(f"Current value: {current_value}", uuid=uuid)
            
            if str(date) in current_value:
                pipe.unwatch()
                log(f"Date {date} already booked.", uuid=uuid, level='WARNING', event='booking.slot_conflict', local_id=local_id, layer='redis_lock', date=str(date))
                return False
            
            log(f"Registering booking for local {local_id} on date {date}.", uuid=uuid)
            new_value = f"{current_value}|{str(date)}" if current_value else str(date)
            pipe.multi()
            pipe.setex(local_id, exp, new_value)
            pipe.execute()
            pipe.unwatch()
            log(f"Registered booking for local {local_id} on date {date}.", uuid=uuid)
            return True
        except redis.WatchError:
            pipe.unwatch()
            return False

def waitAndRegisterBooking(local_id, date, max_timeout=MAX_TIMEOUT_WAIT_BOOKING, uuid=None, sleep_time=0.1):
    if is_redis_test_mode(): return
    redis_connection = create_redis_connection()
    uuid = uuid or generateUUID()
    log(f"Waiting for booking for local {local_id} on date {date}.", uuid=uuid)
    time_init = datetime.now()
    retries = 0

    while (datetime.now() - time_init).seconds < max_timeout:
        try:
            success = perform_atomic_booking(redis_connection, local_id, date, uuid=uuid)
        except (redis.ConnectionError, redis.TimeoutError, ConnectionError, OSError) as e:
            log(f"Redis connection error, reconnecting: {e}", uuid=uuid, level='WARNING')
            time.sleep(min(sleep_time * 5, 1.0))
            redis_connection = create_redis_connection()
            continue
        if success:
            log(f"Local {local_id} registered booking for date {date}.", uuid=uuid)
            if retries:  # solo si hubo que esperar (poco frecuente): alimenta la telemetría de contención (#225)
                log(f"Local {local_id} waited for the booking lock.", uuid=uuid, event='booking.lock_waited', local_id=local_id,
                    waited_ms=round((datetime.now() - time_init).total_seconds() * 1000), attempts=retries)
            return uuid
        retries += 1
        log(f"Local {local_id} is overloaded. Retrying in {sleep_time} seconds.", uuid=uuid, level='DEBUG', event='booking.lock_wait', local_id=local_id)
        time.sleep(sleep_time)

    log(f"Local {local_id} stayed overloaded for {max_timeout}s.", uuid=uuid, level='WARNING', event='booking.lock_timeout', local_id=local_id)
    raise LocalOverloadedException(message=f"Local {local_id} is overloaded. Please try again later.")
    
def unregisterBooking(local_id, date, uuid = None):
                
    log(f'Unregistering booking for local {local_id} on date {date}.', uuid=uuid)
        
    value = get_key_value_cache(local_id)
    
    log(f'get_key_value_cache: {value}', uuid=uuid)
    
    if not value:
        return value
    
    try:
        value = str(value.decode('utf-8'))
    except AttributeError:
        value = str(value)
    
    dates = value.split('|')
    
    if str(date) in dates:
        dates.remove(str(date))
        
        log(f'Dates: {dates}', uuid=uuid)
        
        value = '|'.join(dates)
        
        log(f'Registering booking for local {local_id} on date {date}. Value: {value}', uuid=uuid)
        
        register_key_value_cache(local_id, value)
        
    return value

def createOrUpdateBooking(new_booking, local_id: int = None, bookingModel: BookingModel = None, commit = True, local:LocalModel = None, force = False, _uuid = None,
                           origin: str = ORIGIN_WEB, created_by_worker_id: int = None):
    """Crea o actualiza una reserva. `origin` y `created_by_worker_id` (#248) solo se aplican al **crear**: modificar una reserva nunca cambia quién la creó.
    Los fija el endpoint según la sesión; jamás vienen del cuerpo de la petición."""
    
    session = None    
            
    new_booking['services_ids'] = list(set(new_booking['services_ids']))
    new_booking['client_name'] = new_booking['client_name'].strip().title()
    
    current_services_ids = set()  # los que la reserva ya tiene: los conserva aunque se hayan desactivado
    
    if bookingModel:
        current_services_ids = {service.id for service in bookingModel.services}
        if [service.id for service in bookingModel.services] == new_booking['services_ids'] and 'worker_id' not in new_booking:
            new_booking['worker_id'] = bookingModel.worker_id
    
    if not local_id:
        if not local:
            raise LocalNotFoundException()
        local_id = local.id
    else:
        local = LocalModel.query.get(local_id)
        if not local:
            raise LocalNotFoundException(id = local_id)
    
    worker_id = new_booking['worker_id'] if 'worker_id' in new_booking else None
    
    try:
        datetime_init: datetime = naiveToAware(new_booking['datetime_init'], local.location)
    except ValueError:
        raise ValueError('Invalid date format.')
    
    if not force and datetime_init < now(local.location):
        raise PastDateException()
    
    total_duration = 0
    services = []
            
    date = datetime_init.date()
    
    uuid = None
    
    try:
        
        # client_name = new_booking['client_name']
        
        uuid = waitAndRegisterBooking(local_id, date, uuid=_uuid)
        
        
                    
        for service_id in new_booking['services_ids']:
            service = ServiceModel.query.get(service_id)
            if not service or service.work_group.local_id != local_id:
                raise ServiceNotFoundException(id = service_id)
            if not force and not service.work_group.active:
                raise ServiceNotFoundException(id = service_id)
            if not force and not service.active and service.id not in current_services_ids:
                raise ServiceNotFoundException(id = service_id)
            total_duration += service.duration
            
            if len(services) > 0 and service.work_group_id != services[0].work_group_id:
                raise WrongServiceWorkGroupException()
                
            services.append(service)
            
        if not services:
            raise ServiceNotFoundException(id = 0)
        
        new_booking.pop('services_ids')
        
        datetime_end = datetime_init + timedelta(minutes=total_duration)
            
        new_booking['datetime_end'] = datetime_end
                
        week_day = WeekdayModel.query.filter_by(weekday=WEEK_DAYS[datetime_init.weekday()]).first()
        
        if not week_day:
            raise WeekdayNotFoundException()
        
        if not force and not getTimetable(local_id, week_day.id, datetime_init=datetime_init, datetime_end=datetime_end):
            raise LocalUnavailableException()
        
        if not force and getClosedDays(local_id, datetime_init, datetime_end):
            raise ClosedDayException()
        
        if worker_id:
            worker = WorkerModel.query.get(worker_id)
            if not worker or worker.local_id != local_id:
                raise WorkerNotFoundException(id = worker_id)
            
            if not force and services[0].work_group_id not in [wg.id for wg in worker.work_groups.all()]:
                raise WrongWorkerWorkGroupException()
            
            
            if not force:
                
                bookings = getBookings(local_id, datetime_init, datetime_end, status=[CONFIRMED_STATUS, PENDING_STATUS], worker_id=worker_id)
                    
                if bookings and (bookingModel is None or len(bookings) > 1 or bookings[0].id != bookingModel.id):
                    raise WorkerUnavailableException()
                
        else: 
                    
            workers = list(services[0].work_group.workers.all())
            
            worker_id = searchWorkerBookings(local_id, datetime_init, datetime_end, workers, bookingModel.id if bookingModel else None)
            
            if not worker_id:
                if not force:
                    log("No worker is free for the requested slot.", level='WARNING', event='booking.slot_conflict', local_id=local_id, layer='database')
                    raise AlredyBookingExceptionException()
                            
                workers = list(workers)
                
                random.shuffle(workers)
                
                worker_id = workers[0].id
        
        new_status = new_booking.pop('status') if 'status' in new_booking else (PENDING_STATUS if bookingModel is None else bookingModel.status.status)
        
        status = StatusModel.query.filter_by(status=new_status).first()
        
        if not status:
            raise StatusNotFoundException()
        
        new_booking['status_id'] = status.id
        new_booking['worker_id'] = worker_id
        
        is_new_booking = bookingModel is None

        booking = bookingModel or BookingModel(**new_booking)
        booking.services = services

        if is_new_booking:
            booking.server_name = SERVER_NAME
            booking.origin = origin
            if origin == ORIGIN_WORKER:
                booking.staff_creation = BookingStaffCreationModel(worker_id=created_by_worker_id)
        
        booking.uuid_log = uuid
        
        try:
            
            if bookingModel:
            
                if bookingModel.status_id != status.id:
                    do_commit = False
                    if status.status == CONFIRMED_STATUS:
                        confirmBooking(booking, session = session, commit=do_commit)
                    elif status.status == CANCELLED_STATUS:
                        cancelBooking(booking, session = session, commit=do_commit)
                    elif status.status == PENDING_STATUS:
                        pendingBooking(booking, session = session, commit=do_commit)
                
                for key, value in new_booking.items():
                    setattr(booking, key, value)
            
            max_attempts = 3
            
            for i in range(max_attempts):
            
                try:
                    addAndCommit(booking, session, rollback=False) if commit else addAndFlush(booking, session, rollback=False)
                except OperationalError as e:
                    if i == max_attempts - 1:
                        rollback(session)
                        raise e
                    time.sleep(1)
        except SQLAlchemyError as e:
            raise e
        
        if commit:
            unregisterBooking(local_id, date, uuid=uuid)
            sync_booking_client(booking, local_id, _uuid=_uuid)  # el teléfono pudo cambiar: el cliente sigue al día
        
        def once(func):
            func.__called__ = False
            def wrapper(*args, **kwargs):
                if not func.__called__:
                    func.__called__ = True
                    return func(*args, **kwargs)
            return wrapper
        
        unregister_once_callback = once(lambda: unregisterBooking(local_id, date, uuid=uuid))
        
        return booking, unregister_once_callback
    except LocalOverloadedException as e:
        raise e
    except Exception as e:
        
        unregisterBooking(local_id, date, uuid=uuid)
        
        raise e

def calculatEndTimeBooking(booking):
    total_duration = sum(service.duration for service in booking.services)
    datetime_end = booking.datetime_init + timedelta(minutes=total_duration)
    booking.datetime_end = datetime_end
    return booking

def calculateExpireBookingToken(datetime_end: datetime, location):
                           
    datetime_end = naiveToAware(datetime_end, location)
                           
    diff = datetime_end - now(location)
                        
    return diff

def checkTimetableBookings(local_id):
    
    local = LocalModel.query.get(local_id)
    
    if not local:
        raise LocalNotFoundException(id = local_id)
    
    bookings = getBookings(local_id, datetime_init = DATETIME_NOW, datetime_end = None, status = [CONFIRMED_STATUS, PENDING_STATUS])
    
    for booking in bookings:
        week_day = WeekdayModel.query.filter_by(weekday=WEEK_DAYS[booking.datetime_init.weekday()]).first()
        if not getTimetable(local_id, week_day.id, datetime_init=booking.datetime_init, datetime_end=booking.datetime_end):
            raise BookingsConflictException(f'There is a booking [{booking.id}] that overlaps with the timetable.')
    
    return True

# Evento de log por estado al que pasa una reserva (catálogo en helpers/LogEvents.py)
STATUS_EVENTS = {CANCELLED_STATUS: 'booking.cancelled', CONFIRMED_STATUS: 'booking.confirmed', PENDING_STATUS: 'booking.pending'}

def cancelBooking(booking: BookingModel, comment = None, session = None, commit = True) -> BookingModel:
    return changeBookingStatus(booking, CANCELLED_STATUS, comment, session = session, commit = commit)
        
def confirmBooking(booking: BookingModel, comment = None, session = None, commit = True) -> BookingModel:
    return changeBookingStatus(booking, CONFIRMED_STATUS, comment, session = session, commit = commit)

def pendingBooking(booking: BookingModel, comment = None, session = None, commit = True) -> BookingModel:
    return changeBookingStatus(booking, PENDING_STATUS, comment, session = session, commit = commit)

def markBookingAbsent(booking: BookingModel, worker_id=None, _uuid=None) -> BookingModel:
    """Marca la reserva como ausente. Sin comentario ni correo: no se envía nada al cliente (#249). Solo si sigue confirmada o hecha en el momento de
    escribir (una cancelación concurrente gana: `BookingStatusChangedException`, #270)."""
    changeBookingStatus(booking, ABSENT_STATUS, expected=(CONFIRMED_STATUS, DONE_STATUS))
    log("Booking marked as absent.", uuid=_uuid, event='booking.absent_marked', booking_id=booking.id, worker_id=worker_id)
    return booking

def unmarkBookingAbsent(booking: BookingModel, local_id: str, worker_id=None, _uuid=None) -> BookingModel:
    """Deshace la ausencia: vuelve a `D` si la cita ya terminó y a `C` si no. Como `N` libera el hueco (los solapes solo miran `C`/`P`), antes de volver
    a `C` se comprueba que nadie lo haya ocupado; si lo ocupó, `BookingsConflictException`."""
    local = LocalModel.query.get(local_id)
    if naiveToAware(booking.datetime_end, local.location) < now(local.location):
        changeBookingStatus(booking, DONE_STATUS, expected=(ABSENT_STATUS,))
    else:
        # Cita futura (solo se llega aquí tras un `force` de la dueña): el hueco que liberó la ausencia pudo ocupar una reserva pública. Comprobar y escribir
        # van dentro del lock de la capa 1 (el mismo que usa el alta), así que ninguna reserva se cuela entre la comprobación y el commit (#270).
        date = booking.datetime_init.date()
        uuid = waitAndRegisterBooking(local_id, date, uuid=_uuid)
        try:
            overlapping = [b for b in getBookings(local_id, booking.datetime_init, booking.datetime_end, status=[CONFIRMED_STATUS, PENDING_STATUS],
                                                  worker_id=booking.worker_id, _uuid=_uuid) if b.id != booking.id]
            if overlapping:
                raise BookingsConflictException(f'The worker already has another booking at that time [{overlapping[0].id}].')
            changeBookingStatus(booking, CONFIRMED_STATUS, expected=(ABSENT_STATUS,))
        finally:
            unregisterBooking(local_id, date, uuid=uuid)
    log("Absent mark removed.", uuid=_uuid, event='booking.absent_unmarked', booking_id=booking.id, worker_id=worker_id)
    return booking

def changeBookingStatus(booking, status_name, comment = None, session = None, commit = True, expected = None) -> BookingModel:
    """Cambia el estado. Con `expected` (nombres de estado) el cambio es condicional: un `UPDATE ... WHERE status_id IN (...)` en la propia BD, para que dos
    peticiones simultáneas no se pisen (gana la primera; la otra recibe `BookingStatusChangedException`)."""
    try:
        found = StatusModel.query.filter_by(status=status_name).first()
        
        if not found:
            raise StatusNotFoundException(f"Status '{status_name}' was not found")
        
        if expected:
            expected_ids = [s.id for s in StatusModel.query.filter(StatusModel.status.in_(expected)).all()]
            changed = BookingModel.query.filter(BookingModel.id == booking.id, BookingModel.status_id.in_(expected_ids)).update(
                {'status_id': found.id, 'datetime_updated': datetime.utcnow()}, synchronize_session=False)
            if not changed:
                rollback(session)
                raise BookingStatusChangedException()
            db_commit(session) if commit else db_flush(session)
            (session or db.session).refresh(booking)
        else:
            booking.status_id = found.id
            if comment: booking.comment = comment
            addAndCommit(booking, session = session) if commit else addAndFlush(booking, session = session)
        log(f"Booking status changed to '{status_name}'.", event=STATUS_EVENTS.get(status_name, 'booking.status_changed'), booking_id=booking.id)
        return booking
    except SQLAlchemyError as e:
        rollback()
        raise e