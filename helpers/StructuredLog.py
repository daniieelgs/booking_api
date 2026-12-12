"""Logs estructurados (#216): JSON Lines con campos fijos, un `uuid` de flujo, escritura asíncrona y ficheros por día.

Visión general (detalle y catálogo de eventos en `docs/logging.md`):
- `emit(...)` (lo llama `globals.log`) construye un `LogRecord` con el evento y sus campos y lo encola: la petición **no** escribe
  en disco ni formatea. Un hilo (`QueueListener`) da formato (JSON, con redacción de datos personales) y escribe.
- El contexto del flujo (`uuid`, `service`, `task_id`...) vive en un `ContextVar`: `bind(...)` lo fija, y todo log posterior del
  mismo flujo (petición HTTP o tarea de Celery) lo hereda sin pasarlo a mano.
- Cola acotada: si se llena, se **descarta** la línea y se cuenta (`log.dropped`); la API nunca se bloquea por el log.
- Ficheros por día y por servicio, abiertos en modo *append* y escritos con un único `os.write` por línea (sin renombrar nunca:
  varios procesos pueden escribir el mismo fichero sin carreras de rotación): `app-AAAA-MM-DD.jsonl` (API),
  `celery-...` (worker y beat), `reminders-...` (recordatorios) y `error-...` (WARNING o superior de todos). Fecha en UTC.
- Seguro ante `fork` (Apache/Celery prefork): los hilos no sobreviven al fork, así que el hijo reconstruye su cola y su hilo.
- No importa `globals` (la configuración se le pasa en `configure`), para evitar ciclos y poder probarlo aislado.
"""
import atexit
import contextvars
import json
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import traceback
from datetime import datetime, timezone

from helpers.LogSanitizer import redact_text, sanitize_data

LOGGER_NAME = 'booking_app'
DEFAULT_EVENT = 'app.message'
MAX_MESSAGE = 10000  # caracteres de `msg` (el traceback va aparte, completo, en `error.stack`)

# Campos de primer nivel (orden de salida). Lo demás que se pase a `log(...)` va dentro de `data`.
TOP_LEVEL_FIELDS = ('origin_uuid', 'local_id', 'booking_id', 'client_id', 'task_id', 'retries', 'method', 'route', 'status',
                    'duration_ms', 'ip')

SERVICE_FILES = {
    'api': 'app',
    'worker': 'celery',
    'beat': 'celery',
    'reminder-worker': 'reminders',
    'reminder-beat': 'reminders',
}
LEVEL_GROUP = {'api': 'API', 'worker': 'CELERY', 'beat': 'CELERY', 'reminder-worker': 'REMINDERS', 'reminder-beat': 'REMINDERS'}

# Librerías ruidosas: solo avisos, salvo que se pida lo contrario con su propia variable de nivel
QUIET_LOGGERS = ('werkzeug', 'urllib3', 'sqlalchemy.engine', 'PIL', 'matplotlib', 'asyncio')


# ---------------------------------------------------------------- contexto del flujo

_context = contextvars.ContextVar('booking_log_context', default=None)


def bind(**fields):
    """Fija campos de contexto para los logs siguientes de este flujo. Devuelve un token para `reset`."""
    current = dict(_context.get() or {})
    current.update({k: v for k, v in fields.items() if v is not None})
    return _context.set(current)


def reset(token) -> None:
    try:
        _context.reset(token)
    except (ValueError, RuntimeError):  # token de otro contexto: no debe romper la petición
        _context.set({})


def get_context() -> dict:
    return dict(_context.get() or {})


def current_uuid():
    return (_context.get() or {}).get('uuid')


# ---------------------------------------------------------------- formato

def _iso(created: float) -> str:
    return datetime.fromtimestamp(created, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f'{int(created * 1000) % 1000:03d}Z'


def _default_event(record) -> str:
    return getattr(record, 'log_event', None) or (DEFAULT_EVENT if record.name == LOGGER_NAME else f'lib.{record.name}')


def build_entry(record, service: str, server_name: str) -> dict:
    """Diccionario con los campos fijos de una línea de log (todo ya redactado)."""
    merged = {**getattr(record, 'log_ctx', {}), **getattr(record, 'log_fields', {})}
    entry = {
        'ts': _iso(record.created),
        'level': record.levelname,
        'event': _default_event(record),
        'msg': redact_text(record.getMessage()[:MAX_MESSAGE]),
    }
    if merged.get('uuid'):
        entry['uuid'] = merged['uuid']
    entry['service'] = merged.get('service') or service
    if server_name:
        entry['server_name'] = server_name
    for key in TOP_LEVEL_FIELDS:
        value = merged.get(key)
        if value is not None:
            entry[key] = value
    data = getattr(record, 'log_data', None)
    if data:
        entry['data'] = sanitize_data(data)
    exc = getattr(record, 'log_exc', None)
    if exc or record.exc_text:
        entry['error'] = {
            'type': exc[0] if exc else 'Error',
            'message': redact_text(exc[1]) if exc else '',
            'stack': redact_text(record.exc_text or ''),
        }
    return entry


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, server_name: str):
        super().__init__()
        self.service, self.server_name = service, server_name

    def format(self, record) -> str:
        return json.dumps(build_entry(record, self.service, self.server_name), ensure_ascii=False, default=str, separators=(',', ':'))


class TextFormatter(logging.Formatter):
    """Línea legible para desarrollo: `[ts] LEVEL [uuid] event - msg k=v`, y el traceback debajo."""

    def __init__(self, service: str, server_name: str):
        super().__init__()
        self.service, self.server_name = service, server_name

    def format(self, record) -> str:
        e = build_entry(record, self.service, self.server_name)
        extras = ' '.join(f'{k}={e[k]}' for k in TOP_LEVEL_FIELDS if k in e)
        if 'data' in e:
            extras = f'{extras} data={json.dumps(e["data"], ensure_ascii=False, default=str)}'.strip()
        line = f'[{e["ts"]}] {e["level"]} [{e.get("uuid", "-")}] {e["event"]} - {e["msg"]}' + (f' | {extras}' if extras else '')
        if 'error' in e:
            line += f'\n{e["error"]["stack"] or e["error"]["type"]}'
        return line


# ---------------------------------------------------------------- escritura

class DailyFileHandler(logging.Handler):
    """Un fichero por día (`<dir>/<nombre>-AAAA-MM-DD.jsonl`, fecha UTC) en modo append, sin renombrar nunca.

    Cada línea se escribe con un único `os.write` sobre un descriptor `O_APPEND`: el sistema operativo las serializa entre
    procesos, aunque sean tracebacks largos (con `FileHandler` y su búfer se podrían partir e intercalar).
    """

    def __init__(self, directory: str, name: str, level=logging.NOTSET, uid=None, gid=None):
        super().__init__(level)
        self.directory, self.name = directory, name
        self.uid, self.gid = uid, gid  # propietario y grupo de los ficheros (None = los del proceso); ver LOG_FILE_UID/LOG_FILE_GID
        self._fd = None
        self._day = None

    def path_for(self, day: str) -> str:
        return os.path.join(self.directory, f'{self.name}-{day}.jsonl')

    def _open_for_today(self) -> int:
        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        if self._fd is None or day != self._day:
            self._close()
            os.makedirs(self.directory, exist_ok=True)
            self._fd = os.open(self.path_for(day), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
            self._day = day
            self._apply_owner(self._fd)
        return self._fd

    def _apply_owner(self, fd: int) -> None:
        """Los contenedores corren como root y el modo es 0640: sin esto solo root lee los logs desde el host. Si no hay permiso para el
        cambio (proceso sin privilegios, Windows) se ignora: los logs siguen escribiéndose."""
        if self.uid is None and self.gid is None:
            return
        try:
            os.fchown(fd, -1 if self.uid is None else self.uid, -1 if self.gid is None else self.gid)
        except (OSError, AttributeError):
            pass

    def _close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def emit(self, record) -> None:
        try:
            os.write(self._open_for_today(), (self.format(record) + '\n').encode('utf-8'))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        self._close()
        super().close()


class _StdoutHandler(logging.StreamHandler):
    """Escribe en la salida **original** del proceso: Celery redirige `sys.stdout` a un logger y escribir ahí crearía un bucle."""

    def __init__(self):
        super().__init__(sys.__stdout__ or sys.stdout)


class BoundedQueueHandler(logging.handlers.QueueHandler):
    """Cola acotada: si se llena descarta la línea y lo cuenta, en lugar de bloquear la petición."""

    REPORT_EVERY = 5.0

    def __init__(self, q):
        super().__init__(q)
        self.dropped = 0
        self._last_report = 0.0

    def prepare(self, record):
        # Se ejecuta en el hilo que loguea: aquí se captura el contexto y la traza (en el hilo del listener ya no existen)
        if record.exc_info:
            etype, value, tb = record.exc_info
            record.log_exc = (getattr(etype, '__name__', 'Error'), str(value))
            if not record.exc_text:  # otro handler (p. ej. el de pytest) puede haberla formateado ya
                record.exc_text = ''.join(traceback.format_exception(etype, value, tb))
        record.exc_info = None
        record.stack_info = None
        record.msg = record.getMessage()
        record.args = None
        record.log_ctx = get_context()
        return record

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1
            return
        now = time.monotonic()
        if self.dropped and now - self._last_report >= self.REPORT_EVERY:
            summary = logging.LogRecord(LOGGER_NAME, logging.WARNING, __file__, 0, f'Log queue full: {self.dropped} lines dropped', None, None)
            summary.log_event, summary.log_ctx, summary.log_fields = 'log.dropped', {}, {}
            summary.log_data = {'dropped': self.dropped}
            try:
                self.queue.put_nowait(summary)
                self.dropped = 0
                self._last_report = now
            except queue.Full:
                pass


class _DropCeleryChatter(logging.Filter):
    """Celery cuenta cada tarea recibida y terminada por su cuenta; ya la registramos con más campos (`task.finished`)."""

    NOISY = ('celery.app.trace', 'celery.worker.strategy')

    def filter(self, record) -> bool:
        return not (record.name in self.NOISY and record.levelno < logging.WARNING)


class _DedupFlaskError(logging.Filter):
    """`@log_route` ya registró (`http.error`) esta excepción con su traza: no la repitas desde el logger de Flask."""

    def filter(self, record) -> bool:
        if record.name != 'flask.app' or not record.exc_info:
            return True
        return not getattr(record.exc_info[1], '_booking_logged', False)


# ---------------------------------------------------------------- configuración

_lock = threading.RLock()
_state = {'listener': None, 'queue': None, 'handler': None, 'config': None}


def detect_service(argv=None, environ=None) -> str:
    """`api`, `worker`, `beat`, `reminder-worker` o `reminder-beat`, deducido de cómo se arrancó el proceso (o de `LOG_SERVICE`)."""
    environ = os.environ if environ is None else environ
    forced = environ.get('LOG_SERVICE')
    if forced:
        return forced
    argv = list(sys.argv if argv is None else argv)
    joined = ' '.join(argv)
    if 'celery' not in joined.lower() and 'make_celery' not in joined:
        return 'api'
    if 'make_celery_reminders' in joined:
        return 'reminder-beat' if 'beat' in argv else 'reminder-worker'
    if 'beat' in argv:
        return 'beat'
    if 'worker' in argv:
        return 'reminder-worker' if _consumes_reminders(argv) else 'worker'
    return 'api'


def _consumes_reminders(argv) -> bool:
    for i, arg in enumerate(argv):
        if arg in ('-Q', '--queues') and i + 1 < len(argv):
            return argv[i + 1].split(',') == ['reminders']
        if arg.startswith('--queues='):
            return arg.split('=', 1)[1].split(',') == ['reminders']
    return False


def level_for(service: str, environ=None, default='INFO') -> int:
    """Nivel efectivo: `LOG_LEVEL_<API|CELERY|REMINDERS>` si existe, si no `LOG_LEVEL` y, si no, el valor por defecto."""
    environ = os.environ if environ is None else environ
    name = environ.get(f'LOG_LEVEL_{LEVEL_GROUP.get(service, "API")}') or environ.get('LOG_LEVEL') or default
    return _level_no(name, logging.INFO)


def _level_no(level, fallback=logging.INFO) -> int:
    if isinstance(level, int):
        return level
    value = logging.getLevelName(str(level).upper())
    return value if isinstance(value, int) else fallback


def configured() -> bool:
    return _state['listener'] is not None


def current_config():
    return dict(_state['config']) if _state['config'] else None


def configure(*, service=None, server_name='', level=logging.INFO, log_dir='private/logs', fmt='json', queue_size=10000,
              to_stdout=True, to_files=True, file_uid=None, file_gid=None) -> None:
    """(Re)construye el sistema de logs del proceso. Idempotente: llamarlo otra vez sustituye al anterior."""
    service = service or detect_service()
    config = dict(service=service, server_name=server_name, level=level, log_dir=log_dir, fmt=fmt, queue_size=queue_size,
                  to_stdout=to_stdout, to_files=to_files, file_uid=file_uid, file_gid=file_gid)
    with _lock:
        _stop_listener()
        formatter_cls = TextFormatter if fmt == 'text' else JsonFormatter
        handlers = []
        if to_files:
            main = DailyFileHandler(log_dir, SERVICE_FILES.get(service, 'app'), uid=file_uid, gid=file_gid)
            main.setFormatter(JsonFormatter(service, server_name))
            errors = DailyFileHandler(log_dir, 'error', level=logging.WARNING, uid=file_uid, gid=file_gid)
            errors.setFormatter(JsonFormatter(service, server_name))
            handlers += [main, errors]
        if to_stdout:
            out = _StdoutHandler()
            out.setFormatter(formatter_cls(service, server_name))
            handlers.append(out)

        q = queue.Queue(maxsize=queue_size)
        qh = BoundedQueueHandler(q)
        qh.addFilter(_DedupFlaskError())
        qh.addFilter(_DropCeleryChatter())
        listener = logging.handlers.QueueListener(q, *handlers, respect_handler_level=True)
        listener.start()

        root = logging.getLogger()
        for existing in [h for h in root.handlers if isinstance(h, BoundedQueueHandler)]:
            root.removeHandler(existing)
        root.addHandler(qh)
        root.setLevel(level)
        for noisy in QUIET_LOGGERS:
            logging.getLogger(noisy).setLevel(logging.WARNING)

        _state.update(listener=listener, queue=q, handler=qh, config=config)


def _stop_listener() -> None:
    listener, qh = _state['listener'], _state['handler']
    if qh is not None:
        logging.getLogger().removeHandler(qh)
    if listener is not None:
        try:
            listener.stop()  # procesa lo pendiente y cierra los ficheros
        except Exception:
            pass
        for handler in listener.handlers:
            try:
                handler.close()
            except Exception:
                pass
    _state.update(listener=None, queue=None, handler=None)


def shutdown() -> None:
    with _lock:
        _stop_listener()


def flush(timeout: float = 5.0) -> bool:
    """Espera a que se escriba lo encolado (para tests y para cerrar). True si quedó vacío."""
    q = _state['queue']
    if q is None:
        return True
    deadline = time.monotonic() + timeout
    while q.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    return not q.unfinished_tasks


def _after_fork_in_child() -> None:
    # El hilo del listener no existe en el hijo (Apache/Celery prefork): se reconstruye sin intentar parar el del padre.
    config = _state['config']
    if config is None or _state['listener'] is None:
        return
    _state.update(listener=None, queue=None, handler=None)
    configure(**config)


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork_in_child)
atexit.register(shutdown)


# ---------------------------------------------------------------- emisión

def emit(message, level='INFO', event=None, uuid=None, error=None, data=None, **fields) -> None:
    """Registra una línea. `fields` con nombre de `TOP_LEVEL_FIELDS` (`booking_id`, `local_id`...) va en primer nivel; el resto,
    en `data`. `uuid` explícito manda sobre el del contexto. Nunca lanza: un fallo del log no debe romper una reserva."""
    levelno = _level_no(level)
    logger = logging.getLogger(LOGGER_NAME)
    if not configured():
        _fallback(message, levelno, event, uuid, error)
        return
    if not logger.isEnabledFor(levelno):
        return
    top = {}
    extra = dict(data or {})
    for key, value in fields.items():
        if value is None:
            continue
        (top if key in TOP_LEVEL_FIELDS else extra)[key] = value
    if uuid:
        top['uuid'] = uuid
    exc_info = None
    if isinstance(error, BaseException):
        exc_info = (type(error), error, error.__traceback__)
    elif error is not None:
        extra['error'] = str(error)
    logger.log(levelno, str(message), exc_info=exc_info, stacklevel=3,
               extra={'log_event': event, 'log_fields': top, 'log_data': extra})


def _fallback(message, levelno, event, uuid, error) -> None:
    """Antes de `configure` (imports tempranos, scripts): una línea de texto a stderr, para no perder nada."""
    try:
        line = f'[{logging.getLevelName(levelno)}] [{uuid or current_uuid() or "-"}] {event or DEFAULT_EVENT} - {redact_text(message)}'
        if isinstance(error, BaseException):
            line += '\n' + redact_text(''.join(traceback.format_exception(type(error), error, error.__traceback__)))
        print(line, file=sys.stderr)
    except Exception:
        pass
