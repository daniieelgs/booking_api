
import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import os
import re
import smtplib
import socket
import time
from db import addAndCommit, rollback
from globals import log_exception
from globals import DEFAULT_LOCATION_TIME, EMAIL_CANCELLED_PAGE, EMAIL_CONFIRMATION_PAGE, EMAIL_CONFIRMED_PAGE, EMAIL_REMINDER_PAGE, EMAIL_UPDATED_PAGE, KEYWORDS_PAGES, DEBUG, EmailType, get_fqdn_cache, log
from helpers.DatetimeHelper import longDateEs, naiveToAware, now, relativeDayEs
from helpers.LogSanitizer import mask_email
from helpers.StagingGuard import email_allowed
from helpers.path import generatePagePath
from helpers.security import decrypt_str
from models.booking import BookingModel
from models.local import LocalModel
from models.local_settings import LocalSettingsModel
from models.session_token import SessionTokenModel
from models.smtp_settings import SmtpSettingsModel
from resources.public_files import generateFileResponse
from dateutil.relativedelta import relativedelta

from dotenv import load_dotenv


def generate_message_id(domain):
    return f"<{int(time.time())}.{get_fqdn_cache()}@{domain}>"

def send_mail(smtp_mail, smtp_user, smtp_passwd, smtp_host, smtp_port, to, subject, domain, content, type, name = None, _uuid = None) -> bool:

    # Modo de pruebas (#252): datos y SMTP reales, pero solo se entrega a la lista permitida. El resto se da por enviado (sin reintentos).
    if not email_allowed(to):
        log(f"Staging mode: mail to {mask_email(to)} not delivered (not in STAGING_EMAIL_ALLOWLIST).", uuid=_uuid, event='email.staging_blocked')
        return True

    log(f"Sending mail to {mask_email(to)}...", uuid=_uuid)
    log(f"Host: {smtp_host}:{smtp_port}. Subject: {subject}", uuid=_uuid)

    email = MIMEMultipart()
    email["From"] = f'{name} <{smtp_mail}>' if name else smtp_mail
    email["To"] = to
    email["Subject"] = subject
    email["Message-ID"] = generate_message_id(domain)
    
    email.attach(MIMEText(content, type))
    
    if DEBUG:
        load_dotenv()
        if os.getenv('EMAIL_TEST_MODE', 'False') == 'True':
            log("Email test mode activated.", uuid=_uuid)
            return True

    # print("Email test mode not activated.")

    try:
                
        server = smtplib.SMTP(smtp_host, smtp_port)
        server.starttls()
            
        server.login(smtp_user, smtp_passwd)
        server.sendmail(smtp_mail, to, email.as_string())
        server.quit()
        log(f"Mail sent to {mask_email(to)}.", uuid=_uuid, event='email.sent', smtp_host=smtp_host)
        return True
    except Exception as e:
        log(f"FATAL ERROR. Mail not sent to {mask_email(to)}.", uuid=_uuid, level="ERROR", event='email.smtp_failed', smtp_host=smtp_host, error=e)
        return False


def next_quota_reset(reset, date_now, step):
    """
    Returns (new_reset, expired) for a send-quota reset date (naive, local time).

    - reset is None: the quota had no reset date; start one `step` from now (expired=False, counter is kept).
    - reset already passed: first reset after now, in steps counted from the ORIGINAL date so a monthly reset on
      the 31st keeps day 31 in the months that have it (relativedelta clips to the last day otherwise).
    - otherwise: unchanged.
    `step` is a function k -> relativedelta/timedelta to add to `reset` for k steps.
    """
    now_naive = date_now.replace(tzinfo=None)

    if reset is None:
        return now_naive + step(1), False

    if reset > now_naive:
        return reset, False

    k = 1
    while reset + step(k) <= now_naive:
        k += 1

    return reset + step(k), True


def mail_local_sender(local_settings: LocalSettingsModel, to, subject, content, type, name, location_local = DEFAULT_LOCATION_TIME, _uuid = None, on_provider = None) -> bool:
    """Envía por el primer SMTP del local con cuota libre. `on_provider(smtp)` (opcional) se llama con el proveedor que lo envió."""
    
    smtp_settings = local_settings.smtp_settings.order_by(SmtpSettingsModel.priority).all()
    if not smtp_settings:
        log(f"Error. SMTP settings not found. Local: {local_settings.local.name}", uuid=_uuid, level="WARNING")
        return False
        
    for smtp in smtp_settings:
        
        max_day = smtp.max_send_per_day
        max_month = smtp.max_send_per_month
        
        date_now = now(location_local)
        
        modify_day = False
        modify_month = False
        
        if max_day:
                        
            smtp.reset_send_per_day, expired = next_quota_reset(smtp.reset_send_per_day, date_now, lambda k: datetime.timedelta(days=k))
            
            if expired:
                smtp.send_per_day = 0
                
            if smtp.send_per_day >= max_day:
                log(f"Error. Max send per day reached. Local: {local_settings.local.name}", uuid=_uuid, level="WARNING")
                continue
            
            smtp.send_per_day += 1
            modify_day = True
                
        if max_month:
                        
            smtp.reset_send_per_month, expired = next_quota_reset(smtp.reset_send_per_month, date_now, lambda k: relativedelta(months=+k))
            
            if expired:
                smtp.send_per_month = 0
            
            if smtp.send_per_month >= max_month:
                if modify_day:
                    smtp.send_per_day -= 1
                log(f"Error. Max send per month reached. Local: {local_settings.local.name}", uuid=_uuid, level="WARNING")
                continue
        
            smtp.send_per_month += 1
            modify_month = True
            
        try:
            addAndCommit(smtp)
        except Exception as e:
            log(f"FATAL ERROR. SMTP settings not saved. Local: {local_settings.local.name}", uuid=_uuid, level="ERROR", error=e)
            log_exception()
            rollback()
            return False
        
        if send_mail(smtp.mail, smtp.user, decrypt_str(smtp.password), smtp.host, smtp.port, to, subject, local_settings.domain, content, type, name, _uuid=_uuid):
            if on_provider:
                on_provider(smtp)
            return True
        else:
            log(f"Error. Mail not sent. Local: {local_settings.local.name}", uuid=_uuid, level="WARNING")
            if modify_day: smtp.send_per_day -= 1
            if modify_month: smtp.send_per_month -= 1
            
            try:
                addAndCommit(smtp)
            except Exception as e:
                log(f"FATAL ERROR. SMTP settings not saved. Local: {local_settings.local.name}", uuid=_uuid, level="ERROR", error=e)
                log_exception()
                rollback()
                            
    return False
    
def optional_block(name: str):
    """Bloque de plantilla entre `<!-- NAME:START -->` y `<!-- NAME:END -->`; se elimina entero si su enlace no está configurado."""
    return re.compile(r'<!--\s*%s:START\s*-->.*?<!--\s*%s:END\s*-->' % (name, name), re.S)


UNSUBSCRIBE_BLOCK = optional_block('UNSUBSCRIBE')
UPDATE_BLOCK = optional_block('UPDATE')
HTML_COMMENT = re.compile(r'<!--.*?-->', re.S)


def warn_about_empty_links(local: LocalModel, page, template: str, uuid_log, links):
    """Avisa (no aborta) si la plantilla lleva un enlace **visible** cuyo valor no está configurado: el botón saldría con `href=""`.

    Se ignoran los marcadores dentro de comentarios HTML (los botones desactivados, p. ej. el de cambiar) y los de bloques opcionales
    que ya se han quitado. Un aviso por correo y enlace, en el log, con el nombre del ajuste que falta.
    """
    visible = HTML_COMMENT.sub('', template)
    for marker, setting, value in links:
        if marker in visible and not value:
            log(f"The page '{page}' shows {marker} but the setting '{setting}' is empty; the link will be blank. Local: {local.name}",
                uuid=uuid_log, level='WARNING')


def render_page(local: LocalModel, local_settings: LocalSettingsModel, book:BookingModel, booking_token, page, unsubscribe_link = '', template_text = None): #TODO mostrar estado de la reserva
    """Cuerpo y asunto del correo. `template_text` (opcional) es la plantilla ya leída; sin él se lee la página del local en disco."""
    
    confirmation_link:str = local_settings.confirmation_link if local_settings.confirmation_link is not None else ""
    confirmation_link = confirmation_link.replace(KEYWORDS_PAGES['BOOKING_TOKEN'], booking_token)

    cancel_link:str = local_settings.cancel_link if local_settings.cancel_link is not None else ""
    cancel_link = cancel_link.replace(KEYWORDS_PAGES['BOOKING_TOKEN'], booking_token)
    
    update_link:str = local_settings.update_link if local_settings.update_link is not None else ""
    update_link = update_link.replace(KEYWORDS_PAGES['BOOKING_TOKEN'], booking_token)
    
    # Enlace de baja (solo recordatorios): con el token de la reserva. Sin enlace configurado, la plantilla pierde su bloque
    # (<!-- UNSUBSCRIBE:START --> ... <!-- UNSUBSCRIBE:END -->) para no dejar un botón sin destino.
    unsubscribe_link = (unsubscribe_link or '').replace(KEYWORDS_PAGES['BOOKING_TOKEN'], booking_token)
    
    client_name = book.client_name
    local_name = local.name
    date = book.datetime_init.strftime("%d/%m/%Y")
    time = book.datetime_init.strftime("%H:%M")
    # `datetime_init` es hora de reloj del local (ver DatetimeHelper): "hoy" se calcula con el reloj de ese mismo local.
    date_long = longDateEs(book.datetime_init)
    day_relative = relativeDayEs(book.datetime_init.date(), now(local.location or DEFAULT_LOCATION_TIME).date())
    comment = book.comment if book.comment is not None else ""
    service = ", ".join([service.name for service in book.services])
    cost = str(book.total_price)
    worker = book.worker.name + ((" " + book.worker.last_name ) if book.worker.last_name is not None else "")
    address_maps = local_settings.maps or ''
    address = local.address or ''
    phone_contact = local_settings.phone_contact or ''
    email_contact = local_settings.email_contact or ''
    timeout_confirm_booking = str(int(local_settings.booking_timeout / 60)) if local_settings.booking_timeout and local_settings.booking_timeout > 0 else 0
    website = local_settings.website or ''
    whatsapp_link = local_settings.whatsapp or ''
    
    uuid_log = book.uuid_log or ''
    
    try:
        if template_text is None:
            response = generateFileResponse(local.id, generatePagePath(page))
            template = response.get_data().decode('utf-8')
        else:
            template = template_text
        # Bloques opcionales: sin enlace configurado se quitan enteros, en vez de dejar un botón sin destino (`href=""`).
        if not unsubscribe_link:
            template = UNSUBSCRIBE_BLOCK.sub('', template)
        if not update_link:
            template = UPDATE_BLOCK.sub('', template)
        warn_about_empty_links(local, page, template, book.uuid_log, (
            (KEYWORDS_PAGES['CONFIRMATION_LINK'], 'confirmation_link', confirmation_link),
            (KEYWORDS_PAGES['CANCEL_LINK'], 'cancel_link', cancel_link),
            (KEYWORDS_PAGES['UPDATE_LINK'], 'update_link', update_link),
            (KEYWORDS_PAGES.get('UNSUBSCRIBE_LINK', '{unsubscribe_link}'), 'unsubscribe_link', unsubscribe_link)))
        
        mail_body = (
                    template
                    .replace(KEYWORDS_PAGES['CONFIRMATION_LINK'], confirmation_link)
                    .replace(KEYWORDS_PAGES['CANCEL_LINK'], cancel_link)
                    .replace(KEYWORDS_PAGES['UPDATE_LINK'], update_link)
                    .replace(KEYWORDS_PAGES.get('UNSUBSCRIBE_LINK', '{unsubscribe_link}'), unsubscribe_link)
                    .replace(KEYWORDS_PAGES['CLIENT_NAME'], client_name)
                    .replace(KEYWORDS_PAGES['LOCAL_NAME'], local_name)
                    .replace(KEYWORDS_PAGES['DATE'], date)
                    .replace(KEYWORDS_PAGES.get('DATE_LONG', '{date_long}'), date_long)
                    .replace(KEYWORDS_PAGES.get('DAY_RELATIVE', '{day_relative}'), day_relative)
                    .replace(KEYWORDS_PAGES['TIME'], time)
                    .replace(KEYWORDS_PAGES['SERVICE'], service)
                    .replace(KEYWORDS_PAGES['COST'], cost)
                    .replace(KEYWORDS_PAGES['WORKER'], worker)
                    .replace(KEYWORDS_PAGES['ADDRESS-MAPS'], address_maps)
                    .replace(KEYWORDS_PAGES['ADDRESS'], address)
                    .replace(KEYWORDS_PAGES['PHONE_CONTACT'], phone_contact)
                    .replace(KEYWORDS_PAGES['EMAIL_CONTACT'], email_contact)
                    .replace(KEYWORDS_PAGES['TIMEOUT_CONFIRM_BOOKING'], str(timeout_confirm_booking))
                    .replace(KEYWORDS_PAGES['WEBSITE'], website)
                    .replace(KEYWORDS_PAGES['WHATSAPP_LINK'], whatsapp_link)
                    .replace(KEYWORDS_PAGES['COMMENT'], comment)
                    .replace(KEYWORDS_PAGES['UUID_LOG'], uuid_log)
                    )
        subject = mail_body.split("<title>")[1].split("</title>")[0]
        
        return (mail_body, subject)
        
    except Exception as e:
        log(f"Could not render the email page '{page}': {e}", level='ERROR', uuid=book.uuid_log, error=e)
        if DEBUG:
            load_dotenv()
            if os.getenv('EMAIL_TEST_MODE', 'False') == 'True':
                return ("Body Mail Test Mode", "Subject Test Mode")
        log_exception()
        return False

def send_mail_booking(local: LocalModel, book:BookingModel, booking_token, page, email_type: EmailType, _uuid = None, unsubscribe_link = '') -> bool:
    
    log(f"Sending mail. Email type: {email_type}. Local: {local.name}", uuid=_uuid)
    
    to = book.client_email
    
    local_settings = local.local_settings
    if not local_settings:
        log(f"Error. Local settings not found. Local: {local.name}", uuid=_uuid, level="WARNING")
        return False
    
    if email_type == EmailType.CONFIRM_EMAIL and (not local_settings.booking_timeout or local_settings.booking_timeout == -1): #TODO check
        log(f"Error. Timeout not found. Local: {local.name}", uuid=_uuid, level="WARNING")    
        return False
    
    log(f"Rendering page. Local: {local.name}", uuid=_uuid)
    renderPage = render_page(local, local_settings, book, booking_token, page, **({'unsubscribe_link': unsubscribe_link} if unsubscribe_link else {}))

    if not renderPage:
        log(f"Error. Page not found. Local: {local.name}", uuid=_uuid, level="WARNING")
        return False

    mail_body, subject = renderPage

    return mail_local_sender(local_settings, to, subject, mail_body, 'html', local.name, location_local = local.location, _uuid=_uuid)

def send_confirm_booking_mail(local: LocalModel, book:BookingModel, booking_token, _uuid = None) -> bool:
    return send_mail_booking(local, book, booking_token, EMAIL_CONFIRMATION_PAGE, EmailType.CONFIRM_EMAIL, _uuid=_uuid)

def send_confirmed_booking_mail(local: LocalModel, book: BookingModel, booking_token, _uuid = None) -> bool:
    return send_mail_booking(local, book, booking_token, EMAIL_CONFIRMED_PAGE, EmailType.CONFIRMED_EMAIL, _uuid=_uuid)

def send_cancelled_booking_mail(local: LocalModel, book: BookingModel, booking_token, _uuid = None) -> bool:
    return send_mail_booking(local, book, booking_token, EMAIL_CANCELLED_PAGE, EmailType.CANCELLED_EMAIL, _uuid=_uuid)

def send_updated_booking_mail(local: LocalModel, book: BookingModel, booking_token, _uuid = None) -> bool:
    return send_mail_booking(local, book, booking_token, EMAIL_UPDATED_PAGE, EmailType.UPDATED_EMAIL, _uuid=_uuid)

def send_reminder_booking_mail(local: LocalModel, book: BookingModel, booking_token, unsubscribe_link = '', _uuid = None) -> bool:
    return send_mail_booking(local, book, booking_token, EMAIL_REMINDER_PAGE, EmailType.REMINDER_EMAIL, _uuid = _uuid, unsubscribe_link = unsubscribe_link)
