from datetime import datetime
from enum import Enum
import json
from logging.handlers import TimedRotatingFileHandler
import socket
import sys
import threading
import traceback
import uuid
from dotenv import load_dotenv
import logging
import os

from flask import Request, Response

from helpers import StagingGuard, StructuredLog
from helpers.LogSanitizer import describe_request, describe_response

load_dotenv(verbose=True, override=True)

VERSION = '1.12.0'

DEFAULT_SECRET_JWT = '303333537232571254035672536717968198213'
DEFAULT_CRYPTO_JWT = 'RkElcKTNxr_IfO-puTA7ZjiD9EisBbi0Zeo_Z00NrPA='
DEFAULT_CRYPTO_KEY_ENDS_EQUAL = 0
DEFAULT_DATABASE_URI = 'sqlite:///data.db'
DEFAULT_API_PREFIX = 'api/v1'
DEFAULT_PASSWORD_SIZE = 8
DEFAULT_EXPRIE_TOKEN = 30
DEFAULT_EXPIRE_ACCESS = 5

DEFAULT_CELERY_BROKER_URL = 'redis://localhost:6379/0'
DEFAULT_CELERY_RESULT_BACKEND = 'redis://localhost:6379/0'

DEFAULT_DAILY_HOUR = 3
DEFAULT_DAILY_MINUTE = 0

DEFAULT_REDIS_HOST = 'localhost'
DEFAULT_REDIS_PORT = 6379
DEFAULT_REDIS_PASSWORD = ''

SERVER_NAME = os.getenv('SERVER_NAME', 'localhost')

DEFAULT_ADMIN_IDENTITY = '744656b1e8a24f998685134efabe2f3f'
DEFAULT_JWT_ALGORITHM = 'HS256'

DEFAULT_API_TITLE = 'Booking API'
DEFAULT_API_VERSION = 'v1'
DEFAULT_OPENAPI_VERSION = '3.0.3'
DEFAULT_OPENAPI_URL_PREFIX = '/'
DEFAULT_OPENAPI_SWAGGER_UI_PATH = '/swagger-ui'
DEFAULT_OPENAPI_SWAGGER_UI_URL = 'https://cdn.jsdelivr.net/npm/swagger-ui-dist/'

DEFAULT_PENDING_STATUS = 'P'
DEFAULT_CONFIRMED_STATUS = 'C'
DEFAULT_DONE_STATUS = 'D'
DEFAULT_CANCELLED_STATUS = 'X'
DEFAULT_ABSENT_STATUS = 'N'  # «Ausente»: el cliente no se presentó (#249)

DEFAULT_ADMIN_ROLE = 'A'
DEFAULT_LOCAL_ROLE = 'L'
DEFAULT_USER_ROLE = 'U'
DEFAULT_WORKER_ROLE = 'W'

DEFAULT_WEEK_DAYS = 'MO-TU-WE-TH-FR-SA-SU'

WORKER_ID_GET = 'worker_id'
WORK_GROUP_ID_GET = 'work_group_id'
STATUS_LIST_GET = 'status'
DATE_GET = 'date'
DATETIME_INIT_GET = 'datetime_init'
DATETIME_END_GET = 'datetime_end'
FORMAT_GET = 'format'
DAYS_GET = 'days'
SESSION_GET = 'session'

DEFAULT_PARAM_FILE_NAME = 'file'
DEFAULT_IMAGE_TYPE_GALLERY = 'gallery'
DEFAULT_IMAGE_TYPE_LOGOS = 'logos'

DEFAULT_ALLOWED_EXTENSIONS = 'png,jpg,jpeg,html,xml'

DEFAULT_IMAGES_FOLDER = 'images'
DEFAULT_PAGES_FOLDER = 'pages'

DEFAULT_EMAIL_CONFIRMATION_PAGE = "email_confirmation.html"
DEFAULT_EMAIL_CONFIRMED_PAGE = "email_confirmed.html"
DEFAULT_EMAIL_CANCELLED_PAGE = "email_cancelled.html"
DEFAULT_EMAIL_UPDATED_PAGE = "email_updated.html"

DEFAULT_KEYWORDS_PAGES = {
    "CONFIRMATION_LINK": "{confirmation_link}",
    "CANCEL_LINK": "{cancel_link}",
    "UPDATE_LINK": "{update_link}",
    "BOOKING_TOKEN": "{booking_token}",
    "CLIENT_NAME": "{client_name}",
    "LOCAL_NAME": "{local_name}",
    "DATE": "{date}",
    "DATE_LONG": "{date_long}",
    "DAY_RELATIVE": "{day_relative}",
    "TIME": "{time}",
    "SERVICE": "{service}",
    "COST": "{cost}",
    "WORKER": "{worker}",
    "ADDRESS-MAPS": "{address_maps}",
    "ADDRESS": "{address}",
    "PHONE_CONTACT": "{phone_contact}",
    "TIMEOUT_CONFIRM_BOOKING": "{timeout_confirm_booking}",
    "EMAIL_CONTACT": "{email_contact}",
    "WHATSAPP_LINK": "{whatsapp_link}",
    "WEBSITE": "{website}",
    "COMMENT": "{comment}",
    "UUID_LOG": "{uuid_log}",
    "UNSUBSCRIBE_LINK": "{unsubscribe_link}"
}

DEFAULT_TIMEOUT_CONFIRM_BOOKING = 60

DEFAULT_LOCATION_TIME = 'Europe/Madrid'

DEFAULT_MIN_TIMEOUT_CONFIRM_BOOKING = 5

DEFAULT_RETRY_SEND_EMAIL = 120

DEFAULT_MAX_RETRIES_SEND_EMAIL = 12

DEFAULT_EMAIL_CLAIM_TTL = 300

DEFAULT_CELERY_VISIBILITY_TIMEOUT = 1800

DEFAULT_MAX_TIMEOUT_WAIT_BOOKING = 5

DEFAULT_HEALTH_WORKER_TIMEOUT = 1.0

DEFAULT_HEALTH_CACHE_SECONDS = 10

#---- LOGGING CONFIG --------------

LOGGING_LEVELS = {
    'DEBUG': logging.DEBUG,
    'INFO': logging.INFO,
    'WARNING': logging.WARNING,
    'ERROR': logging.ERROR,
    'CRITICAL': logging.CRITICAL
}

DEFAULT_FILENAME_LOG = 'private/logs/app.log'
DEFAULT_ROTATING_LOG_WHEN = 'midnight'
DEFAULT_MAX_BYTES_LOG = 1024 * 1024 * 10 # 10MB
DEFAULT_BACKUP_COUNT_LOG = 3
DEFAULT_LOGGING_LEVEL = 'INFO'
DEFAULT_LOGGING_FORMAT = "[%(asctime)s] [%(levelname)s] - %(message)s"
DEFAULT_LOG_NAME = 'booking_app'
DEFAULT_LOG_FORMAT = 'json'  # 'json' (servidores) o 'text' (desarrollo)
DEFAULT_LOG_QUEUE_SIZE = 10000  # líneas en cola antes de descartar (la API nunca se bloquea por el log)
DEFAULT_LOG_RETENTION_DAYS = 90  # días que se conservan los logs y los informes de error (los purga #215)

DEFAULT_DB_BACKUP_FOLDER = 'private/db/backup.sql'

#----------------------------------

#---- FALLBACK REPORT CONFIG ------

DEFAULT_REPORTS_FILE = 'private/reports/fallback_reports.json'
DEFAULT_MAX_REPORT_SIZE = 1024 * 64 # 64KB
DEFAULT_MAX_REPORTS_FILE_SIZE = 1024 * 1024 * 10 # 10MB

#----------------------------------

#---- API BACKUP CONFIG ------------

DEFAULT_DB_BACKUP_ENDPOINT = '/upload/sql'
DEFAULT_LOG_BACKUP_ENDPOINT = '/upload/log'

#----------------------------------

#---- TEST CONFIG --------------

DEFAULT_TEST_DATABASE_URI = 'sqlite:///data_test.db'
DEFAULT_BOOKING_TIMEOUT_PERFORMANCE = 4
DEFAULT_API_PREFIX_PERFORMANCE = 'api/test'
DEFAULT_TEST_PERFORMANCE_FOLDER = 'tests/performance'
DEFAULT_EXPORT_DATABASE_PERFORMANCE_FILENAME = 'data_test_performance.sql'

#-------------------------------

# Interruptor general de los recordatorios de reserva. Apagado = el sistema de recordatorios no hace nada: no se barre, no
# se envía, no se registra el consentimiento y la API informa de que no hay recordatorios. El vínculo reserva-cliente se
# mantiene siempre (sirve también para analizar la clientela). Se activa a mano, local a local, con
# `local_reminder_settings`, solo cuando el servidor lo tiene encendido (el secundario lo deja apagado).
DEFAULT_REMINDER_ENABLED = False
REMINDER_ENABLED = os.getenv('REMINDER_ENABLED', str(DEFAULT_REMINDER_ENABLED)).strip().lower() in ('1', 'true', 'yes')

# Parámetros del sistema de recordatorios (los ajustes por local viven en las tablas `local_reminder_*`).
DEFAULT_REMINDER_SWEEP_MINUTES = 5  # cada cuántos minutos corre el barrido (beat)
DEFAULT_REMINDER_SETTINGS_CACHE_SECONDS = 60  # TTL de la caché en memoria de los ajustes de local
DEFAULT_REMINDER_SWEEP_BATCH = 200  # reservas por lote en el barrido
DEFAULT_REMINDER_SWEEP_MAX_SECONDS = 120  # duración máxima de un barrido
DEFAULT_REMINDER_SWEEP_PAUSE_MS = 100  # pausa entre lotes del barrido (la BD es compartida)
DEFAULT_REMINDER_DB_STATEMENT_TIMEOUT_S = 10  # tope por consulta del barrido
DEFAULT_REMINDER_RETRY_MINUTES = 15  # espera entre reintentos de un envío fallido
DEFAULT_REMINDER_MAX_ATTEMPTS = 5  # intentos antes de abandonar un recordatorio
DEFAULT_REMINDER_CLAIM_TTL = 600  # segundos que dura el claim de un envío antes de considerarlo muerto
DEFAULT_REMINDER_ALERT_RETRYING = 20  # aviso (ERROR en el log) si hay más recordatorios con algún intento fallido que esto
DEFAULT_REMINDER_ALERT_OVERDUE_MINUTES = 30  # aviso si un recordatorio que ya tocaba lleva más de esto sin enviarse (cola retrasada)
DEFAULT_REMINDER_QUEUE = 'reminders'  # cola de Celery propia (worker y beat aparte)
DEFAULT_REMINDER_WORKER_NAME = 'reminders'  # prefijo del nodo del worker de recordatorios (`reminders@host`); /health lo distingue del worker de emails
DEFAULT_EMAIL_REMINDER_PAGE = 'email_reminder.html'

REMINDER_SWEEP_MINUTES = int(os.getenv('REMINDER_SWEEP_MINUTES', DEFAULT_REMINDER_SWEEP_MINUTES))
REMINDER_SETTINGS_CACHE_SECONDS = int(os.getenv('REMINDER_SETTINGS_CACHE_SECONDS', DEFAULT_REMINDER_SETTINGS_CACHE_SECONDS))
REMINDER_SWEEP_BATCH = int(os.getenv('REMINDER_SWEEP_BATCH', DEFAULT_REMINDER_SWEEP_BATCH))
REMINDER_SWEEP_MAX_SECONDS = int(os.getenv('REMINDER_SWEEP_MAX_SECONDS', DEFAULT_REMINDER_SWEEP_MAX_SECONDS))
REMINDER_SWEEP_PAUSE_MS = int(os.getenv('REMINDER_SWEEP_PAUSE_MS', DEFAULT_REMINDER_SWEEP_PAUSE_MS))
REMINDER_DB_STATEMENT_TIMEOUT_S = int(os.getenv('REMINDER_DB_STATEMENT_TIMEOUT_S', DEFAULT_REMINDER_DB_STATEMENT_TIMEOUT_S))
REMINDER_RETRY_MINUTES = int(os.getenv('REMINDER_RETRY_MINUTES', DEFAULT_REMINDER_RETRY_MINUTES))
REMINDER_MAX_ATTEMPTS = int(os.getenv('REMINDER_MAX_ATTEMPTS', DEFAULT_REMINDER_MAX_ATTEMPTS))
REMINDER_CLAIM_TTL = int(os.getenv('REMINDER_CLAIM_TTL', DEFAULT_REMINDER_CLAIM_TTL))
REMINDER_ALERT_RETRYING = int(os.getenv('REMINDER_ALERT_RETRYING', DEFAULT_REMINDER_ALERT_RETRYING))
REMINDER_ALERT_OVERDUE_MINUTES = int(os.getenv('REMINDER_ALERT_OVERDUE_MINUTES', DEFAULT_REMINDER_ALERT_OVERDUE_MINUTES))
REMINDER_QUEUE = os.getenv('REMINDER_QUEUE', DEFAULT_REMINDER_QUEUE)
REMINDER_WORKER_NAME = os.getenv('REMINDER_WORKER_NAME', DEFAULT_REMINDER_WORKER_NAME)

# Pool de conexiones a la BD por proceso (opcional: sin valor se usan los de SQLAlchemy, 5 + 10). Los contenedores de recordatorios lo reducen
# para no quitar conexiones a la MariaDB compartida, que atiende las reservas en tiempo real.
DB_POOL_SIZE = int(os.environ['DB_POOL_SIZE']) if os.getenv('DB_POOL_SIZE', '').strip() else None
DB_MAX_OVERFLOW = int(os.environ['DB_MAX_OVERFLOW']) if os.getenv('DB_MAX_OVERFLOW', '').strip() else None
EMAIL_REMINDER_PAGE = os.getenv('EMAIL_REMINDER_PAGE', DEFAULT_EMAIL_REMINDER_PAGE)

DEBUG = os.getenv('FLASK_DEBUG', 'False') == '1' or os.getenv('FLASK_DEBUG', 'False') == 1 or os.getenv('FLASK_DEBUG', 'False') == 'True'

DATABASE_NAME = os.getenv('DATABASE_NAME')
DATABASE_USER = os.getenv('DATABASE_USER')
DATABASE_PASS = os.getenv('DATABASE_PASS')
DATABASE_HOST = os.getenv('DATABASE_HOST')
DATABASE_PORT = os.getenv('DATABASE_PORT')

DATABASE_USER_ROOT = os.getenv('DATABASE_USER_ROOT')
DATABASE_PASS_ROOT = os.getenv('DATABASE_PASS_ROOT')

def getDatabaseUri():
    if DATABASE_NAME and DATABASE_USER and DATABASE_PASS and DATABASE_HOST and DATABASE_PORT:
        return f"mysql+pymysql://{DATABASE_USER}:{DATABASE_PASS}@{DATABASE_HOST}:{DATABASE_PORT}/{DATABASE_NAME}"
    else:
        return DEFAULT_DATABASE_URI

DATABASE_URI = os.getenv("DATABASE_URI", getDatabaseUri())

CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', DEFAULT_CELERY_BROKER_URL)
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND', DEFAULT_CELERY_RESULT_BACKEND)

TIMEZONE = os.getenv('TIMEZONE', DEFAULT_LOCATION_TIME)
# Zona horaria del servidor MariaDB. Los triggers de `booking` fijan `datetime_created`/`datetime_updated` con `NOW()` (hora del servidor de BD, no UTC):
# los recordatorios lo necesitan para saber cuándo se creó una reserva. Debe coincidir con el `TZ` del contenedor de la base de datos.
DATABASE_TIMEZONE = os.getenv('DATABASE_TIMEZONE', DEFAULT_LOCATION_TIME)

DAILY_HOUR = int(os.getenv('DAILY_HOUR', DEFAULT_DAILY_HOUR))
DAILY_MINUTE = int(os.getenv('DAILY_MINUTE', DEFAULT_DAILY_MINUTE))

REDIS_HOST = os.getenv('REDIS_HOST', DEFAULT_REDIS_HOST)
REDIS_PORT = os.getenv('REDIS_PORT', DEFAULT_REDIS_PORT)
REDIS_PASSWORD = os.getenv('REDIS_PASSWORD', DEFAULT_REDIS_PASSWORD) or None

SECRET_JWT = os.getenv('SECRET_JWT', DEFAULT_SECRET_JWT)
CRYPTO_KEY = os.getenv('CRYPTO_KEY', DEFAULT_CRYPTO_JWT)
CRYPTO_KEY_ENDS_EQUAL = int(os.getenv('CRYPTO_KEY_ENDS_EQUAL', DEFAULT_CRYPTO_KEY_ENDS_EQUAL))
CRYPTO_KEY = CRYPTO_KEY + ('=' * CRYPTO_KEY_ENDS_EQUAL)
API_PREFIX = os.getenv('API_PREFIX', DEFAULT_API_PREFIX)

PASSWORD_SIZE = int(os.getenv('PASSWORD_SIZE', DEFAULT_PASSWORD_SIZE))
EXPIRE_TOKEN = int(os.getenv('EXPIRE_TOKEN', DEFAULT_EXPRIE_TOKEN))
EXPIRE_ACCESS = int(os.getenv('EXPIRE_ACCESS', DEFAULT_EXPIRE_ACCESS))

API_TITLE = os.getenv('API_TITLE', DEFAULT_API_TITLE)
API_VERSION = os.getenv('API_VERSION', DEFAULT_API_VERSION)
OPENAPI_VERSION = os.getenv('OPENAPI_VERSION', DEFAULT_OPENAPI_VERSION)
OPENAPI_URL_PREFIX = os.getenv('OPENAPI_URL_PREFIX', DEFAULT_OPENAPI_URL_PREFIX)
OPENAPI_SWAGGER_UI_PATH = os.getenv('OPENAPI_SWAGGER_UI_PATH', DEFAULT_OPENAPI_SWAGGER_UI_PATH)
OPENAPI_SWAGGER_UI_URL = os.getenv('OPENAPI_SWAGGER_UI_URL', DEFAULT_OPENAPI_SWAGGER_UI_URL)

PENDING_STATUS = os.getenv('PENDING_STATUS', DEFAULT_PENDING_STATUS)
CONFIRMED_STATUS = os.getenv('CONFIRMED_STATUS', DEFAULT_CONFIRMED_STATUS)
DONE_STATUS = os.getenv('DONE_STATUS', DEFAULT_DONE_STATUS)
CANCELLED_STATUS = os.getenv('CANCELLED_STATUS', DEFAULT_CANCELLED_STATUS)
ABSENT_STATUS = os.getenv('ABSENT_STATUS', DEFAULT_ABSENT_STATUS)
# Estados finales: la reserva ya no se puede modificar, cancelar ni confirmar
FINAL_STATUSES = (DONE_STATUS, CANCELLED_STATUS, ABSENT_STATUS)
WEEK_DAYS = os.getenv('WEEK_DAYS', DEFAULT_WEEK_DAYS).split('-')

TIMEOUT_CONFIRM_BOOKING = int(os.getenv('TIMEOUT_CONFIRM_BOOKING', DEFAULT_TIMEOUT_CONFIRM_BOOKING))
if TIMEOUT_CONFIRM_BOOKING == -1:
    TIMEOUT_CONFIRM_BOOKING = None
MIN_TIMEOUT_CONFIRM_BOOKING = int(os.getenv('MIN_TIMEOUT_BOOKING', DEFAULT_MIN_TIMEOUT_CONFIRM_BOOKING))
ADMIN_ROLE = os.getenv('ADMIN_ROLE', DEFAULT_ADMIN_ROLE)
LOCAL_ROLE = os.getenv('LOCAL_ROLE', DEFAULT_LOCAL_ROLE)
USER_ROLE = os.getenv('USER_ROLE', DEFAULT_USER_ROLE)
WORKER_ROLE = os.getenv('WORKER_ROLE', DEFAULT_WORKER_ROLE)
PARAM_FILE_NAME = os.getenv('PARAM_FILE_NAME', DEFAULT_PARAM_FILE_NAME)
IMAGE_TYPE_GALLERY = os.getenv('IMAGE_TYPE_GALLERY', DEFAULT_IMAGE_TYPE_GALLERY)
IMAGE_TYPE_LOGOS = os.getenv('IMAGE_TYPE_LOGOS', DEFAULT_IMAGE_TYPE_LOGOS)
ALLOWED_EXTENSIONS = os.getenv('ALLOWED_EXTENSIONS', DEFAULT_ALLOWED_EXTENSIONS).split(',')

IMAGES_FOLDER = os.getenv('IMAGES_FOLDER', DEFAULT_IMAGES_FOLDER)
PAGES_FOLDER = os.getenv('PAGES_FOLDER', DEFAULT_PAGES_FOLDER)

EMAIL_CONFIRMATION_PAGE = os.getenv('EMAIL_CONFIRMATION_PAGE', DEFAULT_EMAIL_CONFIRMATION_PAGE)
EMAIL_CONFIRMED_PAGE = os.getenv('EMAIL_CONFIRMED_PAGE', DEFAULT_EMAIL_CONFIRMED_PAGE)
EMAIL_CANCELLED_PAGE = os.getenv('EMAIL_CANCELLED_PAGE', DEFAULT_EMAIL_CANCELLED_PAGE)
EMAIL_UPDATED_PAGE = os.getenv('EMAIL_UPDATED_PAGE', DEFAULT_EMAIL_UPDATED_PAGE)

KEYWORDS_PAGES = os.getenv('KEYWORDS_PAGES', None)
if KEYWORDS_PAGES:
    KEYWORDS_PAGES = {key.split('"')[1].strip(): value.split('"')[1].strip() for key, value in [keyword.split('":') for keyword in KEYWORDS_PAGES.split(',')]}
else: KEYWORDS_PAGES = DEFAULT_KEYWORDS_PAGES

ADMIN_IDENTITY = os.getenv('ADMIN_IDENTITY', DEFAULT_ADMIN_IDENTITY)
JWT_ALGORITHM = os.getenv('JWT_ALGORITHM', DEFAULT_JWT_ALGORITHM)

ADMIN_TOKEN = os.getenv('ADMIN_TOKEN')

RETRY_SEND_EMAIL = int(os.getenv('RETRY_SEND_EMAIL', DEFAULT_RETRY_SEND_EMAIL))

MAX_RETRIES_SEND_EMAIL = int(os.getenv('MAX_RETRIES_SEND_EMAIL', DEFAULT_MAX_RETRIES_SEND_EMAIL))

# Seconds a copy of an email task 'owns' the send. MUST stay below Celery's visibility_timeout (1 h by default): if a
# worker dies mid-send, the redelivered message has to find the claim expired.
EMAIL_CLAIM_TTL = int(os.getenv('EMAIL_CLAIM_TTL', DEFAULT_EMAIL_CLAIM_TTL))

# Seconds Redis waits for a worker to acknowledge a task before giving it to another worker (Celery's default is 3600).
# A dead worker's task is recovered after about this time; keep it above EMAIL_CLAIM_TTL.
CELERY_VISIBILITY_TIMEOUT = int(os.getenv('CELERY_VISIBILITY_TIMEOUT', DEFAULT_CELERY_VISIBILITY_TIMEOUT))

MAX_TIMEOUT_WAIT_BOOKING = int(os.getenv('MAX_TIMEOUT_WAIT_BOOKING', DEFAULT_MAX_TIMEOUT_WAIT_BOOKING))

HEALTH_WORKER_TIMEOUT = float(os.getenv('HEALTH_WORKER_TIMEOUT', DEFAULT_HEALTH_WORKER_TIMEOUT))
HEALTH_CACHE_SECONDS = float(os.getenv('HEALTH_CACHE_SECONDS', DEFAULT_HEALTH_CACHE_SECONDS))

CERT_SSL = os.getenv('CERT_SSL', None)
KEY_SSL = os.getenv('KEY_SSL', None)

FQDN_CACHE = None

def update_fqdn_cache():
    global FQDN_CACHE
    FQDN_CACHE = socket.getfqdn()

def get_fqdn_cache():
    global FQDN_CACHE
    if not FQDN_CACHE:
        update_fqdn_cache()
    return FQDN_CACHE

#---- LOGGING CONFIG --------------

MAX_BYTES_LOG = int(os.getenv('MAX_BYTES_LOG', DEFAULT_MAX_BYTES_LOG))
BACKUP_COUNT_LOG = int(os.getenv('BACKUP_COUNT_LOG', DEFAULT_BACKUP_COUNT_LOG))

FILENAME_LOG = os.getenv('FILENAME_LOG', DEFAULT_FILENAME_LOG)
ROTATING_LOG_WHEN = os.getenv('ROTATING_LOG_WHEN', DEFAULT_ROTATING_LOG_WHEN)

LOGGING_FORMAT = os.getenv('LOGGING_FORMAT', DEFAULT_LOGGING_FORMAT)  # obsoleto: lo sustituye LOG_FORMAT (JSON); se mantiene por compatibilidad

# Logs estructurados (#216). Nivel: LOG_LEVEL global y, si existe, LOG_LEVEL_API / LOG_LEVEL_CELERY / LOG_LEVEL_REMINDERS por componente
# (DEBUG, INFO, WARNING, ERROR, CRITICAL). LOGGING_LEVEL sigue valiendo como valor global por compatibilidad.
LOG_DIR = os.getenv('LOG_DIR') or (os.path.dirname(os.getenv('FILENAME_LOG', DEFAULT_FILENAME_LOG)) or '.')
LOG_FORMAT = os.getenv('LOG_FORMAT', DEFAULT_LOG_FORMAT).lower()
LOG_QUEUE_SIZE = int(os.getenv('LOG_QUEUE_SIZE', DEFAULT_LOG_QUEUE_SIZE))
LOG_RETENTION_DAYS = int(os.getenv('LOG_RETENTION_DAYS', DEFAULT_LOG_RETENTION_DAYS))
LOG_STDOUT = os.getenv('LOG_STDOUT', '1') != '0'
# Propietario y grupo (numéricos) de los ficheros de log, para que personas concretas los lean desde el host (vacío = los del proceso)
LOG_FILE_UID = int(os.getenv('LOG_FILE_UID')) if os.getenv('LOG_FILE_UID', '').strip() else None
LOG_FILE_GID = int(os.getenv('LOG_FILE_GID')) if os.getenv('LOG_FILE_GID', '').strip() else None

# Almacén de datos (#221, #222, docs/warehouse.md). Apagado por defecto: sin URI no se ejecuta el ETL. La URI apunta al esquema `booking_dw`
# (misma MariaDB y mismo usuario que la API; cambiarla basta para moverlo a otro servidor).
WAREHOUSE_ENABLED = os.getenv('WAREHOUSE_ENABLED', '0').strip().lower() in ('1', 'true', 'yes')
WAREHOUSE_DATABASE_URI = os.getenv('WAREHOUSE_DATABASE_URI', '').strip()
WAREHOUSE_QUEUE = os.getenv('WAREHOUSE_QUEUE', 'warehouse')  # cola de Celery propia (worker y beat aparte)
WAREHOUSE_ETL_INTERVAL_S = int(os.getenv('WAREHOUSE_ETL_INTERVAL_S', 300))  # cada cuánto se ejecuta el ETL incremental
WAREHOUSE_BATCH = int(os.getenv('WAREHOUSE_BATCH', 500))  # reservas por lote (un commit por lote)
WAREHOUSE_OVERLAP_MINUTES = int(os.getenv('WAREHOUSE_OVERLAP_MINUTES', 10))  # se reprocesa este margen: una transacción lenta no se pierde
WAREHOUSE_RECONCILE_DAYS = int(os.getenv('WAREHOUSE_RECONCILE_DAYS', 30))  # ventana en la que se detectan reservas borradas a mano
WAREHOUSE_STATEMENT_TIMEOUT_S = int(os.getenv('WAREHOUSE_STATEMENT_TIMEOUT_S', 30))  # `max_statement_time` de las conexiones del almacén
WAREHOUSE_PAUSE_MS = int(os.getenv('WAREHOUSE_PAUSE_MS', 100))  # pausa entre lotes para no estorbar a las reservas
# Telemetría técnica (#225, docs/telemetry.md). Apagada por defecto. Escribe en las tablas `tel_*` del almacén (necesita `WAREHOUSE_DATABASE_URI`, pero NO
# `WAREHOUSE_ENABLED`, que es solo del ETL) y corre en la cola `warehouse`. Se activa **en cada servidor**: cada uno agrega sus propios logs.
TELEMETRY_ENABLED = os.getenv('TELEMETRY_ENABLED', '0').strip().lower() in ('1', 'true', 'yes')
TELEMETRY_INTERVAL_S = int(os.getenv('TELEMETRY_INTERVAL_S', 300))  # cada cuánto se agregan los logs nuevos
TELEMETRY_SAMPLE_INTERVAL_S = int(os.getenv('TELEMETRY_SAMPLE_INTERVAL_S', 60))  # cada cuánto se miden las colas y /health
TELEMETRY_MAX_BYTES_PER_RUN = int(os.getenv('TELEMETRY_MAX_BYTES_PER_RUN', 16 * 1024 * 1024))  # tope de logs leídos por pasada (el resto, en la siguiente)
TELEMETRY_QUEUES = os.getenv('TELEMETRY_QUEUES', 'priority,default,reminders,warehouse')  # colas de Celery cuya profundidad se mide
TELEMETRY_RETENTION_DAYS = int(os.getenv('TELEMETRY_RETENTION_DAYS', 1095))  # 3 años (decisión del dueño, 17/12/2026); la purga diaria borra lo anterior (suelo de 90 días)
TELEMETRY_TIMEZONE = os.getenv('TELEMETRY_TIMEZONE', 'Europe/Madrid')  # zona horaria con la que el informe habla de horas punta y ventanas

# API de estadísticas (#246, docs/stats-api.md): lee solo del almacén. Límites de rango y filas, y caché en Redis (clave con la versión del almacén).
STATS_MAX_DAYS = int(os.getenv('STATS_MAX_DAYS', 400))  # rango máximo con bucket=day
STATS_MAX_MONTHS = int(os.getenv('STATS_MAX_MONTHS', 120))  # rango máximo con bucket=month (y en /stats/query sin agrupar por día)
STATS_QUERY_DEFAULT_ROWS = int(os.getenv('STATS_QUERY_DEFAULT_ROWS', 100))
STATS_QUERY_MAX_ROWS = int(os.getenv('STATS_QUERY_MAX_ROWS', 500))
STATS_CACHE_TTL_S = int(os.getenv('STATS_CACHE_TTL_S', 300))  # 0 = sin caché
STATS_LOCK_TTL_S = int(os.getenv('STATS_LOCK_TTL_S', 30))  # single-flight: cuánto dura el candado del que calcula
STATS_LOCK_WAIT_S = float(os.getenv('STATS_LOCK_WAIT_S', 5))  # cuánto espera un duplicado antes de calcular por su cuenta
STATS_CACHE_MAX_BYTES = int(os.getenv('STATS_CACHE_MAX_BYTES', 65536))  # una respuesta mayor no se guarda en Redis (comparte instancia con la cola de emails)

# Purga de datos caducados (#215, docs/purge.md). Apagada por defecto: se activa tras ensayarla con --dry-run en el secundario.
PURGE_ENABLED = os.getenv('PURGE_ENABLED', '0').strip().lower() in ('1', 'true', 'yes')
PURGE_HOUR = int(os.getenv('PURGE_HOUR', 4))  # hora local de la tarea diaria (fuera del horario de reservas)
PURGE_MINUTE = int(os.getenv('PURGE_MINUTE', 30))
PURGE_LOG_DAYS = int(os.getenv('PURGE_LOG_DAYS', LOG_RETENTION_DAYS))  # ficheros de log y de informes de error
PURGE_REPORT_DAYS = int(os.getenv('PURGE_REPORT_DAYS', DEFAULT_LOG_RETENTION_DAYS))  # informes del frontend ya rotados
PURGE_REMINDER_DAYS = int(os.getenv('PURGE_REMINDER_DAYS', 90))  # recordatorios terminales, contados desde la hora de la cita
PURGE_TOKEN_GRACE_DAYS = int(os.getenv('PURGE_TOKEN_GRACE_DAYS', 7))  # margen tras la caducidad del token antes de borrar su fila
PURGE_LEGACY_TOKEN_DAYS = int(os.getenv('PURGE_LEGACY_TOKEN_DAYS', 90))  # tokens de local/worker sin caducidad guardada (anteriores a #215): edad mínima
PURGE_BATCH = int(os.getenv('PURGE_BATCH', 500))  # filas por DELETE (un commit por lote)
PURGE_PAUSE_MS = int(os.getenv('PURGE_PAUSE_MS', 200))  # pausa entre lotes para no estorbar a las reservas
PURGE_MAX_SECONDS = int(os.getenv('PURGE_MAX_SECONDS', 600))  # tope por ejecución; lo que falte se purga en la siguiente
# Borrado de reservas antiguas (#220). Interruptor propio y apagado: borra datos de clientes, se activa a mano tras ensayar con `--dry-run`.
PURGE_BOOKINGS_ENABLED = os.getenv('PURGE_BOOKINGS_ENABLED', '0').strip().lower() in ('1', 'true', 'yes')
RETENTION_BOOKING_MONTHS = int(os.getenv('RETENTION_BOOKING_MONTHS', 18))  # meses desde la cita hasta borrar la reserva (decisión del 13/12/2026)
RETENTION_BOOKING_MONTHS_MIN = int(os.getenv('RETENTION_BOOKING_MONTHS_MIN', 6))  # rango en el que un local puede cambiar su plazo
RETENTION_BOOKING_MONTHS_MAX = int(os.getenv('RETENTION_BOOKING_MONTHS_MAX', 36))

# Derechos de acceso y supresión (#223, #224, docs/privacy-requests.md). Los endpoints públicos van apagados hasta que el frontend tenga el formulario; los de administrador no dependen de esto.
PRIVACY_PUBLIC_ENABLED = os.getenv('PRIVACY_PUBLIC_ENABLED', '0').strip().lower() in ('1', 'true', 'yes')
PRIVACY_LINK_TTL_HOURS = int(os.getenv('PRIVACY_LINK_TTL_HOURS', 72))  # vida del enlace de un solo uso (decisión del 13/12/2026)
PRIVACY_HMAC_KEY = os.getenv('PRIVACY_HMAC_KEY', '')  # clave del HMAC del identificador en el registro de solicitudes; sin ella no se registra ni se envía nada
PRIVACY_RATE_IP_PER_HOUR = int(os.getenv('PRIVACY_RATE_IP_PER_HOUR', 10))  # solicitudes públicas por IP y hora
# Límites de peticiones y protección anti-abuso (#204, docs/rate-limits.md). Apagado por defecto: primero `log` (cuenta sin bloquear), luego `enforce`.
RATE_LIMIT_MODE = os.getenv('RATE_LIMIT_MODE', 'off').strip().lower()  # off | log | enforce
RATE_LIMIT_PUBLIC_READ_PER_MINUTE = int(os.getenv('RATE_LIMIT_PUBLIC_READ_PER_MINUTE', 240))  # por IP; 0 desactiva el cubo
RATE_LIMIT_PUBLIC_WRITE_PER_MINUTE = int(os.getenv('RATE_LIMIT_PUBLIC_WRITE_PER_MINUTE', 30))
RATE_LIMIT_BOOKING_CREATE_PER_HOUR = int(os.getenv('RATE_LIMIT_BOOKING_CREATE_PER_HOUR', 20))  # POST /booking/local/{id} por IP y hora
RATE_LIMIT_LOGIN_PER_HOUR = int(os.getenv('RATE_LIMIT_LOGIN_PER_HOUR', 30))  # POST /local/login por IP y hora (adivinar contraseñas)
RATE_LIMIT_FILES_PER_MINUTE = int(os.getenv('RATE_LIMIT_FILES_PER_MINUTE', 1200))  # /public/... (imágenes)
RATE_LIMIT_AUTH_FACTOR = int(os.getenv('RATE_LIMIT_AUTH_FACTOR', 5))  # con un JWT válido, lectura y escritura admiten este múltiplo (el salón comparte IP)
# Topes anti-DoS (#322). El techo anti-flood va muy por encima del uso normal y tiene su propio modo, independiente de RATE_LIMIT_MODE.
RATE_LIMIT_FLOOD_MODE = os.getenv('RATE_LIMIT_FLOOD_MODE', 'off').strip().lower()  # off | log | enforce
RATE_LIMIT_FLOOD_PER_10_SECONDS = int(os.getenv('RATE_LIMIT_FLOOD_PER_10_SECONDS', 300))  # por IP; 0 lo apaga
RATE_LIMIT_FLOOD_FILES_PER_10_SECONDS = int(os.getenv('RATE_LIMIT_FLOOD_FILES_PER_10_SECONDS', 600))  # el mismo techo para `/public/...`
MAX_UPLOAD_BYTES = int(os.getenv('MAX_UPLOAD_BYTES', 16 * 1024 * 1024))  # cuerpo máximo de cualquier petición (subida de imágenes); 0 = sin tope
MAX_ANONYMOUS_BODY_BYTES = int(os.getenv('MAX_ANONYMOUS_BODY_BYTES', 128 * 1024))  # cuerpo máximo sin un JWT válido; 0 = sin tope propio
RATE_LIMIT_STATS_PER_MINUTE = int(os.getenv('RATE_LIMIT_STATS_PER_MINUTE', 120))  # /stats/* por sesión y minuto (siempre activo; 0 lo apaga)
BOOKING_MAX_ACTIVE_PER_CONTACT = int(os.getenv('BOOKING_MAX_ACTIVE_PER_CONTACT', 0))  # reservas activas por teléfono o correo en la reserva pública; 0 = apagado
PUBLIC_BOOKING_RANGE_MAX_DAYS = int(os.getenv('PUBLIC_BOOKING_RANGE_MAX_DAYS', 62))  # rango máximo de fechas en las lecturas públicas de reservas
CLIENT_SEARCH_RATE_PER_MINUTE = int(os.getenv('CLIENT_SEARCH_RATE_PER_MINUTE', 120))  # búsquedas de clientes por sesión y minuto (#267): tecleando con espera de 300 ms salen ~200 como mucho
PRIVACY_RATE_ID_PER_DAY = int(os.getenv('PRIVACY_RATE_ID_PER_DAY', 3))  # solicitudes por correo (o teléfono) y día, para no usar la API como cañón de correo

# Proxies inversos de confianza delante de la app (0 = ninguno: la IP es la de la conexión). Ver docs/logging.md
TRUSTED_PROXIES = int(os.getenv('TRUSTED_PROXIES', '0'))

LOG_NAME = os.getenv('LOG_NAME', DEFAULT_LOG_NAME)

DB_BACKUP_FOLDER = os.getenv('DB_BACKUP_FOLDER', DEFAULT_DB_BACKUP_FOLDER)

_LOGGING_LEVEL = os.getenv('LOGGING_LEVEL', DEFAULT_LOGGING_LEVEL)
LOGGING_LEVEL = LOGGING_LEVELS[_LOGGING_LEVEL] if _LOGGING_LEVEL in LOGGING_LEVELS else LOGGING_LEVELS[DEFAULT_LOGGING_LEVEL]

#---------------------------------

#---- FALLBACK REPORT CONFIG ------

REPORTS_FILE = os.getenv('REPORTS_FILE', DEFAULT_REPORTS_FILE)
MAX_REPORT_SIZE = int(os.getenv('MAX_REPORT_SIZE', DEFAULT_MAX_REPORT_SIZE))
MAX_REPORTS_FILE_SIZE = int(os.getenv('MAX_REPORTS_FILE_SIZE', DEFAULT_MAX_REPORTS_FILE_SIZE))

#----------------------------------

#---- API BACKUP CONFIG ------------

DB_BACKUP_ENDPOINT = os.getenv('DB_BACKUP_ENDPOINT', DEFAULT_DB_BACKUP_ENDPOINT)
LOG_BACKUP_ENDPOINT = os.getenv('LOG_BACKUP_ENDPOINT', DEFAULT_LOG_BACKUP_ENDPOINT)

USERNAME_BACKUP_API = os.getenv('USERNAME_BACKUP_API')
PASSWORD_BACKUP_API = os.getenv('PASSWORD_BACKUP_API')

HOST_BACKUP_API = os.getenv('HOST_BACKUP_API')

#----------------------------------

#---- MODO DE PRUEBAS (#252, docs/staging.md) ------------

# Solo lo enciende docker/docker-compose.staging.yml. Si está encendido y la BD, Redis, el broker o el almacén no son locales, el proceso
# no arranca (helpers/StagingGuard.py); además send_mail solo entrega a STAGING_EMAIL_ALLOWLIST. Apagado = no hace nada.
STAGING_MODE = StagingGuard.is_staging()

StagingGuard.enforce({
    'DATABASE_HOST': DATABASE_HOST, 'DATABASE_URI': DATABASE_URI, 'REDIS_HOST': REDIS_HOST,
    'CELERY_BROKER_URL': CELERY_BROKER_URL, 'CELERY_RESULT_BACKEND': CELERY_RESULT_BACKEND,
    'WAREHOUSE_DATABASE_URI': WAREHOUSE_DATABASE_URI, 'HOST_BACKUP_API': HOST_BACKUP_API,
})

#----------------------------------

#---- SINCRONIZACIÓN DE FICHEROS PÚBLICOS (#319, docs/file-sync.md) ------------

# Apagada por defecto y siempre en el modo de pruebas. Gobierna la tarea diaria y la descarga al vuelo; la sincronización manual no depende de esto.
FILE_SYNC_ENABLED = os.getenv('FILE_SYNC_ENABLED', '0').strip().lower() in ('1', 'true', 'yes') and not STAGING_MODE
# URL pública de este servidor (https://dominio): se anota como origen de lo que se sube aquí. Vacía = las subidas no se pueden descargar desde otro.
FILE_SYNC_SELF_URL = os.getenv('FILE_SYNC_SELF_URL', '').strip()
FILE_SYNC_HOUR = int(os.getenv('FILE_SYNC_HOUR', 5))  # hora local de la tarea diaria
FILE_SYNC_MINUTE = int(os.getenv('FILE_SYNC_MINUTE', 0))
FILE_SYNC_FOLDER = os.getenv('FILE_SYNC_FOLDER', 'private/file-sync')  # manifiesto y papelera

#----------------------------------

#---- TEST CONFIG --------------

DEFAULT_DATABASE_NAME_PERFORMANCE = 'data_test_performance'
DATABASE_NAME_PERFORMANCE = os.getenv('DATABASE_NAME_PERFORMANCE', DEFAULT_DATABASE_NAME_PERFORMANCE)    
DEFAULT_TEST_PERFORMANCE_DATABASE_URI = f'sqlite:///{DATABASE_NAME_PERFORMANCE}.db'
DEFAULT_OVERWRITE_DATABASE_PERFORMANCE = True
TEST_PERFORMANCE = os.getenv('TEST_PERFORMANCE', 'False') == '1' or os.getenv('TEST_PERFORMANCE', 'False') == 1 or os.getenv('TEST_PERFORMANCE', 'False') == 'True'
API_PREFIX_PERFORMANCE = os.getenv('API_PREFIX_PERFORMANCE', DEFAULT_API_PREFIX_PERFORMANCE)
TEST_PERFORMANCE_FOLDER = os.getenv('TEST_PERFORMANCE_FOLDER', DEFAULT_TEST_PERFORMANCE_FOLDER)
EXPORT_DATABASE_PERFORMANCE_FILENAME = os.getenv('EXPORT_DATABASE_PERFORMANCE_FILENAME', DEFAULT_EXPORT_DATABASE_PERFORMANCE_FILENAME)
    
def getDatabaseUriPerformance():
    if DATABASE_USER and DATABASE_PASS and DATABASE_HOST and DATABASE_PORT:
        return f"mysql+pymysql://{DATABASE_USER}:{DATABASE_PASS}@{DATABASE_HOST}:{DATABASE_PORT}/{DATABASE_NAME_PERFORMANCE}"
    else:
        return DEFAULT_DATABASE_NAME_PERFORMANCE
    
TEST_DATABASE_URI = os.getenv("TEST_DATABASE_URI", DEFAULT_TEST_DATABASE_URI)
TEST_PERFORMANCE_DATABASE_URI = os.getenv("TEST_PERFORMANCE_DATABASE_URI", getDatabaseUriPerformance())
OVERWRITE_DATABASE_PERFORMANCE = str(os.getenv("OVERWRITE_DATABASE_PERFORMANCE", DEFAULT_OVERWRITE_DATABASE_PERFORMANCE))
OVERWRITE_DATABASE_PERFORMANCE = OVERWRITE_DATABASE_PERFORMANCE == 'True' or OVERWRITE_DATABASE_PERFORMANCE == '1'
BOOKING_TIMEOUT_PERFORMANCE = int(os.getenv('BOOKING_TIMEOUT_PERFORMANCE', DEFAULT_BOOKING_TIMEOUT_PERFORMANCE))


def is_email_test_mode():
    if DEBUG:
        load_dotenv()
        
        email_test_mode = os.getenv('EMAIL_TEST_MODE', 'False')
        
        return email_test_mode == 'True' or email_test_mode == '1'
    
def is_redis_test_mode():
    if DEBUG:
        load_dotenv()
        
        redis_test_mode = os.getenv('REDIS_TEST_MODE', 'False')
        
        return redis_test_mode == 'True' or redis_test_mode == '1'
    
#-------------------------------

app = None

logger = None

def setApp(_app):
    global app
    app = _app
    
def getApp():
    global app
    return app

def setLogger():
    """Configura los logs estructurados del proceso (helpers/StructuredLog.py, docs/logging.md). Idempotente."""
    global logger

    service = StructuredLog.detect_service()
    StructuredLog.configure(
        service=service,
        server_name=SERVER_NAME,
        level=StructuredLog.level_for(service, default=_LOGGING_LEVEL),
        log_dir=LOG_DIR,
        fmt=LOG_FORMAT,
        queue_size=LOG_QUEUE_SIZE,
        to_stdout=LOG_STDOUT,
        file_uid=LOG_FILE_UID,
        file_gid=LOG_FILE_GID,
    )
    logger = logging.getLogger(StructuredLog.LOGGER_NAME)

def getLogger():
    global logger
    return logger

def log(message, level='INFO', uuid=None, request:Request = None, response:Response = None, error:Exception=None, save_cache=False, event=None, **fields):
    """Registra una línea de log estructurada (JSON). Ver docs/logging.md.

    - `event`: nombre `dominio.accion[.resultado]` del catálogo (helpers/LogEvents.py); sin él sale como `app.message`.
    - `uuid`: flujo al que pertenece; si se omite, el del contexto (petición HTTP o tarea de Celery en curso).
    - `error`: la excepción; el traceback completo va en `error.stack`.
    - `local_id`, `booking_id`, `client_id`, `task_id`, `retries`, `duration_ms`, `status`, `origin_uuid`: campos de primer nivel;
      cualquier otro argumento con nombre va en `data`. Nunca pases emails, teléfonos ni credenciales.
    - `request`/`response`/`save_cache`: se aceptan por compatibilidad; el volcado de peticiones lo hace helpers/RequestLogging.py.
    """
    try:
        data = fields.pop('data', None)
        if request is not None or response is not None:
            data = dict(data or {})
            if request is not None: data['request'] = describe_request(request)
            if response is not None: data['response'] = describe_response(response)
        StructuredLog.emit(message, level=level, event=event, uuid=uuid, error=error, data=data, **fields)
    except Exception as e:
        print(f"Error logging: {e}")
        traceback.print_exc()

    return uuid or StructuredLog.current_uuid()


class EmailType():
    CONFIRM_EMAIL = 0
    CONFIRMED_EMAIL = 1
    CANCELLED_EMAIL = 2
    UPDATED_EMAIL = 3
    REMINDER_EMAIL = 4


def log_exception(message='Exception caught', event='app.exception', uuid=None, **fields):
    """Registra en ERROR la excepción que se está tratando (dentro de un `except`), con su traceback completo.

    Sustituye a `traceback.print_exc()`: la línea va a los logs estructurados (y a error-*.jsonl) con el flujo en curso.
    """
    error = sys.exc_info()[1]
    return log(message, level='ERROR', uuid=uuid, error=error, event=event, **fields)
