from datetime import datetime
import os
import time
from celery import shared_task
from celery import current_task
from dotenv import load_dotenv
import sqlalchemy
from db import addAndCommit, rollback
from helpers.Backup import backup_all
from helpers.EmailController import send_cancelled_booking_mail, send_confirmed_booking_mail, send_updated_booking_mail
from helpers.error.BookingError.BookingNotFoundException import BookingNotFoundException
from helpers.error.LocalError.LocalNotFoundException import LocalNotFoundException
from helpers import StructuredLog
from helpers.security import generateTokens, generateUUID
from models.booking import BookingModel
import globals as globals_module
from globals import REMINDER_QUEUE, DEBUG, CANCELLED_STATUS, CONFIRMED_STATUS, FILENAME_LOG, PENDING_STATUS, EMAIL_CLAIM_TTL, MAX_RETRIES_SEND_EMAIL, RETRY_SEND_EMAIL, USER_ROLE, EmailType, PURGE_ENABLED, WAREHOUSE_ENABLED, WAREHOUSE_QUEUE, is_email_test_mode, log
from models.local import LocalModel
from models.session_token import SessionTokenModel
from helpers.BookingController import calculateExpireBookingToken, cancelBooking
from helpers.ReminderSender import send_reminder
from helpers.ReminderSweep import sweep
from helpers.Database import delete_key_value_cache, get_key_value_cache, register_key_value_cache, set_key_if_absent
     
@shared_task(queue='default')   
def check_booking_status(booking_id):
    
    log('Checking booking status.', level='DEBUG', booking_id=booking_id)
    
    try:
        booking = BookingModel.query.get(booking_id)
    except sqlalchemy.exc.OperationalError as e:
        if DEBUG: #Only for testing
            if os.getenv('EMAIL_TEST_MODE', 'False') == 'True':
                short_msg_error = str(e).split('\n')[0]
                log(f'TEST MODE OperationalError: {short_msg_error}', level='WARNING', booking_id=booking_id)
                return
                        
        raise e
    
    if not booking: 
        log('Booking not found when checking its status.', level='WARNING', booking_id=booking_id)
        return

    if booking.status.status == PENDING_STATUS:
        cancelBooking(booking) #TODO comment
        
        if is_email_test_mode(): return send_mail_task(booking.local_id, booking_id, int(EmailType.CANCELLED_EMAIL))
        
        send_mail_task.delay(booking.local_id, booking_id, int(EmailType.CANCELLED_EMAIL))   
    
def set_email_sent(booking, email_type: int, email_sent, commit = True):
    if email_type == int(EmailType.CONFIRMED_EMAIL): booking.email_confirmed = email_sent
    elif email_type == int(EmailType.CANCELLED_EMAIL): booking.email_cancelled = email_sent
    elif email_type == int(EmailType.UPDATED_EMAIL): booking.email_updated = email_sent
    else: raise Exception(f"Unknown email_type '{email_type}'.")
    
    if commit: addAndCommit(booking)
    
    return booking
        
# A task id is the same across retries and broker redeliveries of the same message, so it identifies "this" email
# request (a second update of a booking is a different task and still sends its own email). The key must outlive
# every possible retry plus an hour of margin.
EMAIL_SENT_KEY_TTL = 60 * RETRY_SEND_EMAIL * (MAX_RETRIES_SEND_EMAIL + 1) + 3600

def email_sent_key(task_id):
    return f'email_sent:{task_id}'

def email_already_sent(task_id):
    """True when a previous run of this same task already sent its email (e.g. Redis redelivered the message)."""
    if not task_id: return False
    try:
        return bool(get_key_value_cache(email_sent_key(task_id)))
    except Exception as e: # Redis down: better a possible duplicate than a lost email
        log("Could not check if the email was already sent.", level="WARNING", error=e)
        return False

# While a copy of the task is sending, another copy of the SAME task (Redis redelivered it, so both fire at the same
# ETA in different processes) must not send too. The claim is short on purpose: if the worker dies mid-send, the
# redelivery (>= visibility_timeout, 1 h by default) must find it expired and send the email (EMAIL_CLAIM_TTL).

def claim_email(task_id):
    """True if this copy may send now. Redis problems never block an email."""
    if not task_id: return True
    try:
        return set_key_if_absent(email_sent_key(task_id) + ':claim', 1, exp=EMAIL_CLAIM_TTL)
    except Exception as e:
        log("Could not claim the email.", level="WARNING", error=e)
        return True

def release_email_claim(task_id):
    if not task_id: return
    try:
        delete_key_value_cache(email_sent_key(task_id) + ':claim')
    except Exception as e:
        log("Could not release the email claim.", level="WARNING", error=e)

# One retry per attempt. A retry waiting longer than the broker's visibility_timeout is redelivered, so several copies
# of the SAME attempt (same task id and same retries counter) fire. Each copy that fails would schedule its own
# retry and the tasks would multiply on every cycle (measured: 11 sends in 560 s instead of 5). The first copy to
# finish an attempt records it; the others skip. Recorded when the attempt ENDS, so a worker that dies mid-attempt
# leaves it undone and the redelivered message runs it again.
def attempt_key(task_id, retries):
    return f'email_attempt_done:{task_id}:{retries}'

def attempt_already_done(task_id, retries):
    if not task_id: return False
    try:
        return bool(get_key_value_cache(attempt_key(task_id, retries)))
    except Exception as e:
        log("Could not check if the attempt was already done.", level="WARNING", error=e)
        return False

def mark_attempt_done(task_id, retries):
    if not task_id: return
    try:
        register_key_value_cache(attempt_key(task_id, retries), 1, exp=EMAIL_SENT_KEY_TTL)
    except Exception as e:
        log("Could not remember that the attempt was done.", level="WARNING", error=e)

def mark_email_sent(task_id):
    if not task_id: return
    try:
        register_key_value_cache(email_sent_key(task_id), 1, exp=EMAIL_SENT_KEY_TTL)
    except Exception as e:
        log("Could not remember that the email was sent.", level="WARNING", error=e)

@shared_task(bind=True, queue='priority', max_retries=MAX_RETRIES_SEND_EMAIL, default_retry_delay=60 * RETRY_SEND_EMAIL)
def send_mail_task(self, local_id, booking_id, email_type: int, _uuid = None):
     
    log(f"Sending email task. Email Type: {email_type}", uuid=_uuid)
    
    if email_already_sent(self.request.id):
        log(f"Email already sent by task {self.request.id}. Skipping the duplicate.", uuid=_uuid, level="WARNING", event='email.skipped', booking_id=booking_id, local_id=local_id, reason='already_sent')
        return
    
    if attempt_already_done(self.request.id, self.request.retries):
        log(f"Attempt {self.request.retries} of task {self.request.id} was already done by another copy. Skipping.", uuid=_uuid, level="WARNING", event='email.skipped', booking_id=booking_id, local_id=local_id, reason='attempt_done')
        return
    
    if not claim_email(self.request.id):
        log(f"Another copy of task {self.request.id} is sending the email. Skipping.", uuid=_uuid, level="WARNING", event='email.skipped', booking_id=booking_id, local_id=local_id, reason='claimed_by_other')
        return
    
    try:
        try:
            result = send_mail_task_body(self, local_id, booking_id, email_type, _uuid)
        except Exception: # includes the Retry that schedules the next attempt
            mark_attempt_done(self.request.id, self.request.retries)
            raise
        mark_attempt_done(self.request.id, self.request.retries)
        return result
    finally:
        release_email_claim(self.request.id) # after marking the attempt: a waiting copy sees one or the other

def send_mail_task_body(self, local_id, booking_id, email_type: int, _uuid = None):
     
    local = LocalModel.query.get(local_id)
    
    if not local:
        log("Local not found", uuid=_uuid, level="WARNING", save_cache=True)
        raise LocalNotFoundException(id=local_id)
    
    local_settings = local.local_settings
    if not local_settings:
        log("Local settings not found", uuid=_uuid, level="WARNING", save_cache=True)
        return
    
    # if not local_settings.booking_timeout or local_settings.booking_timeout == -1: return
    
    StructuredLog.bind(booking_id=booking_id, local_id=local_id)  # todas las líneas de esta tarea (también las de EmailController) los llevan

    booking = BookingModel.query.get(booking_id)
    
    if not booking:
        log("Booking not found", uuid=_uuid, level="WARNING", save_cache=True)
        raise BookingNotFoundException(id = booking_id)
        
    exp = calculateExpireBookingToken(booking.datetime_end, local.location)
    
    token = generateTokens(booking_id, local_id, refresh_token=True, expire_refresh=exp, user_role=USER_ROLE)
                
    if email_type == int(EmailType.CONFIRMED_EMAIL):
        send_mail = send_confirmed_booking_mail
    elif email_type == int(EmailType.CANCELLED_EMAIL):
        send_mail = send_cancelled_booking_mail
    elif email_type == int(EmailType.UPDATED_EMAIL):
        send_mail = send_updated_booking_mail
    else:
        log(f"Unknown email_type '{email_type}'.", uuid=_uuid, level="WARNING", save_cache=True)
        raise Exception(f"Unknown email_type '{email_type}'. CONFIRMED_EMAIL '{EmailType.CONFIRMED_EMAIL}'. Check: {email_type == int(EmailType.CONFIRMED_EMAIL)}")
    
    try:
        success = send_mail(local, booking, token, _uuid = _uuid)
        log(f"Email sent: {success}", uuid=_uuid, level='DEBUG')
        if not success:
            
            set_email_sent(booking, email_type, False)
                        
            if is_email_test_mode(): return
                        
            raise Exception("Failed to send email booking")
        
        try:
            set_email_sent(booking, email_type, True)
        except Exception as e:
            log("FATAL ERROR. Error setting email sent", uuid=_uuid, error=e, level="ERROR", save_cache=True)
            rollback()
            raise e
        
        mark_email_sent(self.request.id)
        
    except Exception as exc:
        #self.default_retry_delay
        exhausted = self.request.retries >= self.max_retries
        if exhausted:
            log("The email could not be sent and the retries are exhausted.", uuid=_uuid, error=exc, level="ERROR", event='email.failed', retries=self.request.retries, type={int(EmailType.CONFIRMED_EMAIL): 'confirmed', int(EmailType.CANCELLED_EMAIL): 'cancelled', int(EmailType.UPDATED_EMAIL): 'updated'}.get(int(email_type), str(email_type)))
        else:
            log(f"Error sending email. Retrying in {self.default_retry_delay} seconds.", uuid=_uuid, error=exc, level="WARNING", event='email.retry', retries=self.request.retries, retry_in_s=self.default_retry_delay)
        self.retry(exc=exc)
        
# Recordatorio de reserva (#133). Cola propia, sin reintentos de Celery: si falla, el barrido vuelve a encontrar la fila.
# Todo el flujo (claim, revalidación, envío, cierre) está en `helpers/ReminderSender.py`.
@shared_task(queue=REMINDER_QUEUE, max_retries=0)
def send_reminder_task(reminder_id, _uuid=None):
    return send_reminder(reminder_id, _uuid=_uuid or generateUUID())

# Barrido (F1.8): crea las filas `reminder` que tocan y encola su envío. Beat lo programa solo con `REMINDER_ENABLED`; con el
# interruptor apagado (p. ej. si se programó antes de apagarlo) termina sin tocar la BD. Ver `helpers/ReminderSweep.py`.
@shared_task(queue=REMINDER_QUEUE, max_retries=0)
def reminder_sweep():
    uuid = generateUUID()
    stats = sweep(lambda reminder_id: send_reminder_task.apply_async(args=[reminder_id], queue=REMINDER_QUEUE), _uuid=uuid)
    return stats.summary()

# ETL del almacén de datos (#222, docs/warehouse.md). Cola propia `warehouse` (worker y beat aparte). Apagado hasta `WAREHOUSE_ENABLED`;
# idempotente, así que si dos ejecuciones coinciden no se dañan (la segunda reprocesa el margen de solape).
@shared_task(queue=WAREHOUSE_QUEUE, max_retries=0)
def warehouse_etl():
    uuid = generateUUID()
    if not WAREHOUSE_ENABLED:
        log('The warehouse ETL is disabled (WAREHOUSE_ENABLED is off).', uuid=uuid, event='warehouse.disabled')
        return False
    from helpers.WarehouseEtl import run_etl
    try:
        return run_etl(uuid=uuid).summary()
    except Exception as e:
        log('The warehouse ETL failed.', uuid=uuid, error=e, level='ERROR', event='warehouse.failed')
        raise


# Telemetría técnica (#225, docs/telemetry.md): agrega los logs nuevos a `tel_*` y muestrea colas y /health. Misma cola que el ETL; apagada hasta
# `TELEMETRY_ENABLED`. La agregación es exactamente-una-vez (suma y desplazamiento en una transacción), así que dos ejecuciones a la vez no duplican.
@shared_task(queue=WAREHOUSE_QUEUE, max_retries=0)
def telemetry_aggregate():
    from helpers import Telemetry
    uuid = generateUUID()
    try:
        return Telemetry.run_scheduled_aggregation(uuid=uuid)
    except Exception as e:
        log('The telemetry aggregation failed.', uuid=uuid, error=e, level='ERROR', event='telemetry.failed', what='aggregate')
        raise


@shared_task(queue=WAREHOUSE_QUEUE, max_retries=0)
def telemetry_sample():
    from helpers import Telemetry
    uuid = generateUUID()
    try:
        return Telemetry.run_scheduled_sample(uuid=uuid)
    except Exception as e:
        log('The telemetry sampling failed.', uuid=uuid, error=e, level='ERROR', event='telemetry.failed', what='sample')
        raise


@shared_task(queue='default')
def purge_expired():
    """Purga diaria de datos caducados (#215, docs/purge.md). Apagada hasta `PURGE_ENABLED=1`; idempotente y por lotes."""
    uuid = generateUUID()
    if not PURGE_ENABLED:
        log('Purge is disabled (PURGE_ENABLED is off).', uuid=uuid, event='purge.disabled')
        return False
    from helpers.Purge import run_purge
    run_purge(dry_run=False, uuid=uuid)
    return True


@shared_task(queue='default')
def sync_public_files():
    """Sincronización diaria de los ficheros públicos con los otros servidores (#319, docs/file-sync.md). Apagada hasta `FILE_SYNC_ENABLED=1`."""
    uuid = generateUUID()
    if not globals_module.FILE_SYNC_ENABLED:
        log('Public files sync is disabled (FILE_SYNC_ENABLED is off).', uuid=uuid, event='file_sync.disabled')
        return False
    from helpers.FileSync import run_sync
    return run_sync(uuid=uuid).status == 'done'


@shared_task(bind=True, queue='default', max_retries=3, default_retry_delay=120)
def send_privacy_link(self, local_id, kind, email, phone=None, _uuid=None):
    """Envía el enlace de una solicitud de acceso o supresión (#223, #224). Idempotente: si el correo falla, el intento queda marcado `failed` y se reintenta."""
    from helpers.PrivacyDelivery import process_link_request
    result = process_link_request(local_id, kind, email, phone=phone, _uuid=_uuid)
    if result == 'failed':
        raise self.retry()
    return result


#execue at especific time
@shared_task(queue='default')
def daily_worker():
    uuid = generateUUID()
    log('Daily worker executed at:', time.strftime('%X'), uuid=uuid)
    
    backup_all(_uuid_log=uuid)
    
    log('Daily worker finished at:', time.strftime('%X'), uuid=uuid, save_cache=True)
    
    #TODO: Add more tasks. Crear vistas en la base datos y eliminar reservas antiguas. Optimizar la base de datos.
