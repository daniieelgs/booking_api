import threading
import time

from flask import current_app
from sqlalchemy import text

from db import db
from globals import HEALTH_CACHE_SECONDS, HEALTH_WORKER_TIMEOUT, REMINDER_WORKER_NAME, is_redis_test_mode, log
from helpers.Database import ping_redis

# Status values returned by GET /health, ordered from healthy to worst. Add new ones here and in compute_status.
STATUS_OK = 'ok'
STATUS_DEGRADED = 'degraded'  # API works but background work is not running (worker down: emails are delayed)
STATUS_ERROR = 'error'        # Redis down: bookings (slot lock) and the task queue fail, read-only endpoints work
STATUS_CRITICAL = 'critical'  # Database down: the API cannot serve anything useful

_worker_cache = {'at': 0.0, 'value': None}
STATUS_STALE_MAX_SECONDS = 15  # mientras otra petición recalcula se sirve el último estado, pero nunca uno más viejo que esto
_status_lock = threading.Lock()
STATUS_CACHE_MAX_SECONDS = 3  # `/health` es público y no tiene límite por IP: una ráfaga no debe convertirse en una consulta a la BD y a Redis por petición (#322)


def check_database() -> bool:
    try:
        db.session.execute(text('SELECT 1'))
        return True
    except Exception as e:
        log('Health check: database does not answer', level='WARNING', error=e)
        try:
            db.session.rollback()
        except Exception:
            pass
        return False


def check_redis() -> bool:
    return ping_redis()


def _has_email_worker(replies) -> bool:
    """True si entre las respuestas al ping hay un worker que NO es el de recordatorios (`reminders@host`).

    `/health` habla del worker que envía los emails de las reservas. El worker de recordatorios (F1.12) está aislado a propósito: que
    esté vivo no dice nada de los emails, y que esté caído tampoco debe degradar la API (las reservas y sus emails siguen).
    """
    return any(not str(node).startswith(f'{REMINDER_WORKER_NAME}@') for reply in (replies or []) for node in reply)


def _ping_worker() -> bool:
    if is_redis_test_mode():
        return True
    try:
        celery = current_app.extensions.get('celery')
        if celery is None:
            return False
        replies = celery.control.ping(timeout=HEALTH_WORKER_TIMEOUT, limit=1)
        if _has_email_worker(replies):
            return True
        if not replies:
            return False
        # Solo ha contestado (la primera) el worker de recordatorios: se pregunta una vez más esperando dos respuestas. Si el de emails
        # está vivo contesta enseguida y la espera es corta; si no, se agota el timeout y el estado es "degraded".
        return _has_email_worker(celery.control.ping(timeout=HEALTH_WORKER_TIMEOUT, limit=2))
    except Exception as e:
        log('Health check: worker ping failed', level='WARNING', error=e)
        return False


def check_worker() -> bool:
    """Any Celery worker of the email queues answering a broadcast ping (the reminders worker does not count). Cached briefly: with no worker every call would block for the
    ping timeout, which would make a public endpoint a cheap way to tie up the API."""
    now = time.monotonic()
    if _worker_cache['value'] is not None and now - _worker_cache['at'] < HEALTH_CACHE_SECONDS:
        return _worker_cache['value']
    value = _ping_worker()
    _worker_cache.update(at=now, value=value)
    return value


def compute_status(database: bool, redis: bool, worker: bool) -> str:
    if not database:
        return STATUS_CRITICAL
    if not redis:
        return STATUS_ERROR
    if not worker:
        return STATUS_DEGRADED
    return STATUS_OK


def get_health_status() -> str:
    """Estado de `/health`, cacheado unos segundos por app (`HEALTH_CACHE_SECONDS`, con un máximo de `STATUS_CACHE_MAX_SECONDS`; 0 lo desactiva)."""
    ttl = min(HEALTH_CACHE_SECONDS, STATUS_CACHE_MAX_SECONDS)
    cached = current_app.extensions.get('health_status')  # (instante, estado)
    if cached is not None and time.monotonic() - cached[0] < ttl:
        return cached[1]
    # Al caducar, solo una petición recalcula: si la BD o Redis van lentos, una ráfaga no debe ocupar todos los hilos esperándolos.
    owner = _status_lock.acquire(blocking=False)
    if not owner and ttl > 0 and cached is not None and time.monotonic() - cached[0] < STATUS_STALE_MAX_SECONDS:
        return cached[1]
    try:
        status = _compute_health_status()
        current_app.extensions['health_status'] = (time.monotonic(), status)
        return status
    finally:
        if owner:
            _status_lock.release()


def _compute_health_status() -> str:
    database = check_database()
    redis = check_redis()
    # The worker is reached through Redis: with Redis down it cannot answer, so do not wait for the timeout.
    worker = check_worker() if redis else False
    status = compute_status(database, redis, worker)
    if status != STATUS_OK:
        log(f'Health check: {status} (database={database}, redis={redis}, worker={worker})', level='WARNING', event='health.degraded', health=status, database=database, redis=redis, worker=worker)
    return status
