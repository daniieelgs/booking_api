from datetime import timedelta
import os
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_smorest import abort, Api
from flask_jwt_extended import JWTManager
from flask_migrate import Migrate
from sqlalchemy.exc import SQLAlchemyError

from flask_cors import CORS

from config import Config

from db import db, deleteAndCommit
from default_config import DefaultConfig

from helpers.RequestLogging import register_request_logging
from helpers.RequestLimits import register_rate_limits
from helpers.SecurityHeaders import register_security_headers
from globals import log_exception
from werkzeug.middleware.proxy_fix import ProxyFix
from globals import MAX_UPLOAD_BYTES, STAGING_MODE, LOG_DIR, FILE_SYNC_HOUR, FILE_SYNC_MINUTE, PURGE_HOUR, PURGE_MINUTE, TRUSTED_PROXIES, API_PREFIX, DB_MAX_OVERFLOW, DB_POOL_SIZE, BACKUP_COUNT_LOG, DAILY_HOUR, DAILY_MINUTE, DB_BACKUP_FOLDER, DEBUG, CERT_SSL, FILENAME_LOG, KEY_SSL, LOG_NAME, LOGGING_FORMAT, LOGGING_LEVEL, MAX_BYTES_LOG, ROTATING_LOG_WHEN, TEST_PERFORMANCE, TIMEZONE, log, setApp, setLogger
from helpers.ReportController import ensureReportsFolder
from models.session_token import SessionTokenModel

from resources.local import blp as LocalBlueprint
from resources.unavaliable_api import generate_unavaliable_api
from resources.work_group import blp as WorkGroupBlueprint
from resources.worker import blp as WorkerBlueprint
from resources.service import blp as ServiceBlueprint
from resources.timetable import blp as TimetableBlueprint
from resources.booking import blp as BookingBlueprint
from resources.files import blp as FilesBlueprint
from resources.public_files import blp as PublicFilesBlueprint
from resources.admin import blp as AdminBlueprint
from resources.close import blp as ClosedBlueprint
from resources.report import blp as ReportBlueprint
from resources.reminder import blp as ReminderBlueprint
from resources.stats import blp as StatsBlueprint
from resources.privacy import blp as PrivacyBlueprint, admin_blp as PrivacyAdminBlueprint
from resources.client import blp as ClientBlueprint
from resources.status import blp as StatusBlueprint

from resources.test import blp as TestBlueprint

from celery_app import celery_config

from celery.schedules import crontab

from tests.config_test_performance import ConfigTestPerformance

import atexit

from pytz import timezone

import logging
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler

#TODO desarrollas sistema de LOGs

def create_app(config: Config = DefaultConfig()):

    # Logging Configuration
    # logger = logging.getLogger(LOG_NAME)
    # logger.setLevel(LOGGING_LEVEL)

    # handler = TimedRotatingFileHandler(FILENAME_LOG, when=ROTATING_LOG_WHEN, interval=1, backupCount=BACKUP_COUNT_LOG)
    # formatter = logging.Formatter(LOGGING_FORMAT)
    # handler.setFormatter(formatter)
    # logger.addHandler(handler)

    FOLDER_LOG = LOG_DIR
    DB_FOLDER = DB_BACKUP_FOLDER[:DB_BACKUP_FOLDER.rfind('/')]
    
    # `exist_ok`: con varios procesos arrancando a la vez (gunicorn) otro puede crear la carpeta entre medias.
    os.makedirs(FOLDER_LOG, exist_ok=True)
    os.makedirs(DB_FOLDER, exist_ok=True)

    ensureReportsFolder()

    setLogger()

    UUID = 'APP'

    log('Starting the application.', uuid=UUID)

    TEMPLATE_FOLDER = config.template_folder
    PUBLIC_FOLDER_URL = config.public_folder_url

    load_dotenv()

    os.environ['PUBLIC_FOLDER'] = config.public_folder
    os.environ['PUBLIC_FOLDER_URL'] = PUBLIC_FOLDER_URL
    os.environ['TIMEOUT_CONFIRM_BOOKING'] = str(config.waiter_booking_status if config.waiter_booking_status else -1)
    
    if DEBUG or os.getenv('EMAIL_TEST_MODE') is None:
        os.environ['EMAIL_TEST_MODE'] = str(config.email_test_mode)
        log(f"EMAIL_TEST_MODE: {config.email_test_mode}", uuid=UUID)
    if DEBUG or os.getenv('REDIS_TEST_MODE') is None:
        os.environ['REDIS_TEST_MODE'] = str(config.redis_test_mode)
        log(f"REDIS_TEST_MODE: {config.redis_test_mode}", uuid=UUID)
    
    log(f"DEBUG: {DEBUG}", uuid=UUID)
    
    load_dotenv()
    
    log(f"Building app...", uuid=UUID)
            
    app = Flask(__name__, template_folder=TEMPLATE_FOLDER)
    # Respaldo del tope de `helpers/RequestLimits.py` para los cuerpos sin Content-Length (#322).
    app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES or None
    CORS(app, expose_headers=['X-Request-ID', 'X-Stats-Cache', 'Retry-After'])
    # Detrás de un proxy inverso de confianza (secundario), la IP real es la que ese proxy añade a X-Forwarded-For.
    # Solo se confía en las últimas `TRUSTED_PROXIES` entradas: nunca en lo que mande el cliente.
    if TRUSTED_PROXIES > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXIES, x_proto=0, x_host=0, x_port=0, x_prefix=0)

    register_request_logging(app)
    register_rate_limits(app)  # después del log de peticiones: el 429 también queda registrado (#204)
    register_security_headers(app, PUBLIC_FOLDER_URL)

    if STAGING_MODE:
        # Que nadie confunda el entorno de pruebas con producción (docs/staging.md): toda respuesta lo declara.
        @app.after_request
        def mark_staging(response):
            response.headers['X-Environment'] = 'staging'
            return response
        
    app.debug = DEBUG
    app.jinja_env.auto_reload = DEBUG
        
    app.config['API_TITLE'] = config.api_title
    app.config['API_VERSION'] = config.api_version
    app.config['OPENAPI_VERSION'] = config.openapi_version
    app.config['OPENAPI_URL_PREFIX'] = config.openapi_url_prefix if DEBUG else None
    app.config['OPENAPI_SWAGGER_UI_PATH'] = config.openapi_swagger_ui_path if DEBUG else None
    app.config['OPENAPI_SWAGGER_UI_URL'] = config.openapi_swagger_ui_url

    ##BBDD
    log(f'Configuring DB', uuid=UUID)
    app.config["SQLALCHEMY_DATABASE_URI"] = config.database_uri
    
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Test each pooled connection before using it: after a MariaDB restart the pool holds dead connections and the
    # first queries of the API and of the Celery worker would fail (OperationalError 2013) until a process restart.
    engine_options = {"pool_pre_ping": True}
    # Pool más pequeño para los procesos de recordatorios (BD compartida con las reservas); sin las variables, el de SQLAlchemy.
    if DB_POOL_SIZE is not None:
        engine_options["pool_size"] = DB_POOL_SIZE
    if DB_MAX_OVERFLOW is not None:
        engine_options["max_overflow"] = DB_MAX_OVERFLOW
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options
    
    app.config['JWT_SECRET_KEY'] = config.secret_jwt
    app.config['JWT_TOKEN_LOCATION'] = ['headers']
    app.config['JWT_HEADER_NAME'] = 'Authorization'
    app.config['JWT_HEADER_TYPE'] = 'Bearer'

    ##Celery
    log(f'Configuring Celery', uuid=UUID)
    
    app.config.from_mapping(
        CELERY=dict(
            broker_url=config.celery_broker_url,
            result_backend=config.celery_result_backend,
            imports="celery_app.tasks",
            task_ignore_result=True,
            timezone=TIMEZONE,
            beat_schedule={
                'notify-every-5-seconds': {
                    'task': 'celery_app.tasks.daily_worker',
                    'schedule': crontab(hour=DAILY_HOUR, minute=DAILY_MINUTE),
                    "options": {"queue": "priority"}
                },
                # Purga de datos caducados (#215): una vez al día, fuera del horario de reservas. No hace nada hasta PURGE_ENABLED=1.
                'purge-expired-data': {
                    'task': 'celery_app.tasks.purge_expired',
                    'schedule': crontab(hour=PURGE_HOUR, minute=PURGE_MINUTE),
                    "options": {"queue": "default"}
                },
                # Ficheros públicos al día con los otros servidores (#319): no hace nada hasta FILE_SYNC_ENABLED=1.
                'sync-public-files': {
                    'task': 'celery_app.tasks.sync_public_files',
                    'schedule': crontab(hour=FILE_SYNC_HOUR, minute=FILE_SYNC_MINUTE),
                    "options": {"queue": "default"}
                },
                # El barrido de recordatorios NO va aquí: lo programa su propio beat (make_celery_reminders.py), para que un segundo
                # beat no duplique las tareas de este (p. ej. el backup diario) y los recordatorios estén aislados.
                # 'execute-daily-at-specific-time': {
                #     'task': 'celery_app.tasks.test_celery',
                #     'schedule': crontab(hour=13, minute=46),  # Reemplaza H con la hora y M con los minutos
                # },
            }    
        ),
    )
    
    # execute_after_x_hours.apply_async(countdown=3600 * X)
        
    celery_config.make_celery(app)
        
    db.init_app(app)
    
    Migrate(app, db)
    
    api = Api(app)
    
    api.spec.components.security_scheme(
        'jwt', {'type': 'http', 'scheme': 'bearer', 'bearerFormat': 'JWT', 'x-bearerInfoFunc': 'app.decode_token'}
    )
    
    jwt = JWTManager(app)
    
    def getApiPrefix(url): return f"/{config.api_prefix}/{url}"
    
    ##JWT CHECK
    
    @jwt.token_in_blocklist_loader
    def check_if_token_in_blocklist(jwt_header, jwt_payload):
        
        try:
            tokenId = jwt_payload['token']
            jti = jwt_payload['jti']
            identity = jwt_payload['sub']
            
            try:
                session_token = SessionTokenModel.query.get(tokenId)
            except SQLAlchemyError as e:
                log_exception()
                abort(500, message = str(e) if DEBUG else 'Could not check the token.')
            
            if not session_token: return True
            
            return not (session_token.jti == jti and session_token.local_id == identity)
            
        except KeyError:
            return True
            
    ##JWT ERRORS
    
    @jwt.invalid_token_loader
    def invalid_token_callback(error):
        # El motivo concreto (firma, algoritmo, formato) va solo al log: al cliente le daría pistas sobre la librería y su configuración
        log(f'JWT rejected: {error}')
        return jsonify({"message": "The token is invalid.", "error": "invalid_token"}), 401
    
    @jwt.needs_fresh_token_loader
    def token_not_fresh_callback(jwt_header, jwt_payload):
        return jsonify({"message": "The token is not fresh.", "error": "fresh_token_required"}), 401
    
    
    @jwt.expired_token_loader
    def expired_token_callback(jwt_header, jwt_payload):
        try:
            deleteAndCommit(SessionTokenModel.query.get(jwt_payload['token']))  
        except Exception as e:
            log_exception()
            abort(500, message = str(e) if DEBUG else 'Could not delete the session token.')
        return jsonify({"message": "The token has expired.", "error": "token_expired"}), 401
    
    @jwt.unauthorized_loader
    def missing_token_callback(error):
        # Antes volcaba por stdout TODAS las cabeceras de la petición (cookies, credenciales): la línea http.request ya deja el 401
        return jsonify({"message": "Missing Authorization Header", "error": "token_unauthorized"}), 401

    @jwt.revoked_token_loader
    def revoked_token_callback(jwt_header, jwt_payload):
        return jsonify({"message": "The token has been revoked.", "error": "token_revoked"}), 401
    
    ##NotImplementedError
    
    @app.errorhandler(NotImplementedError)
    def handle_not_implemented_error(error):
        response = {
            "error_message": str(error),
            "code": 501,
            "status": "Not Implemented"
        }
        return jsonify(response), 501
    
    ##Routes
    
    if TEST_PERFORMANCE:
        
        log("PERFORMANCE TEST MODE ACTIVATED.", uuid=UUID)
        
        @app.get(getApiPrefix('end'))
        def end_test():
            config.drop()
            return jsonify({"message": "Test finished."})
        
        @app.get(getApiPrefix('start'))
        def start_test():
            config.config()
            return jsonify({"message": "Test started."})
        
        n_resources = 5
        
        for i in range(n_resources):
            unaviable_blueprint = generate_unavaliable_api(i)
            api.register_blueprint(unaviable_blueprint, url_prefix='/' + API_PREFIX)
            
    api.register_blueprint(LocalBlueprint, url_prefix=getApiPrefix('local'))
    api.register_blueprint(WorkGroupBlueprint, url_prefix=getApiPrefix('work_group'))
    api.register_blueprint(WorkerBlueprint, url_prefix=getApiPrefix('worker'))
    api.register_blueprint(ServiceBlueprint, url_prefix=getApiPrefix('service'))
    api.register_blueprint(TimetableBlueprint, url_prefix=getApiPrefix('timetable'))
    api.register_blueprint(BookingBlueprint, url_prefix=getApiPrefix('booking'))
    api.register_blueprint(FilesBlueprint, url_prefix=getApiPrefix('files'))
    api.register_blueprint(PublicFilesBlueprint, url_prefix=f'/{PUBLIC_FOLDER_URL}')
    api.register_blueprint(AdminBlueprint, url_prefix=getApiPrefix('admin'))
    api.register_blueprint(ClosedBlueprint, url_prefix=getApiPrefix('close'))
    api.register_blueprint(ReportBlueprint, url_prefix=getApiPrefix('report'))
    api.register_blueprint(ReminderBlueprint, url_prefix=getApiPrefix('reminder'))
    api.register_blueprint(StatsBlueprint, url_prefix=getApiPrefix('stats'))
    api.register_blueprint(PrivacyBlueprint, url_prefix=getApiPrefix('privacy'))
    api.register_blueprint(ClientBlueprint, url_prefix=getApiPrefix('client'))
    api.register_blueprint(PrivacyAdminBlueprint, url_prefix=getApiPrefix('admin/privacy'))
    api.register_blueprint(StatusBlueprint, url_prefix='/')

    if DEBUG: api.register_blueprint(TestBlueprint, url_prefix=getApiPrefix('test'))
    
    ##Loal Routes
    
    # @app.get(f'/{PUBLIC_FOLDER_URL}/<string:resource>')
    # def public(resource):
    #     return app.send_static_file(resource)
                            
    setApp(app)
              
    log('App built.', uuid=UUID, save_cache=True)
                                        
    return app

if TEST_PERFORMANCE:
    
    log("Configuring the application for performance test.")
    
    config_test_performance = ConfigTestPerformance()
    
    config_test_performance.config()
    
    app = create_app(config_test_performance)
    
    atexit.register(config_test_performance.drop)
    
else:
    app = create_app()

if __name__ == '__main__':
    
    cert_ssl = CERT_SSL
    key_ssl = KEY_SSL
    
    if cert_ssl and key_ssl:
        context = (cert_ssl, key_ssl)
        app.run(threaded=True, ssl_context=context)
    else:
        app.run(threaded=True)
    
    
    