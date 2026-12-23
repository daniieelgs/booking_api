"""Límites de peticiones por IP (#204) y topes anti-DoS (#322). Contrato y despliegue en `docs/rate-limits.md`.

Tres ganchos `before_request`, en este orden:

1. **Techo anti-flood** (`RATE_LIMIT_FLOOD_MODE`): por IP, `RATE_LIMIT_FLOOD_PER_10_SECONDS` peticiones cada 10 s, muy por encima del uso normal. Cuenta todo
   salvo `/public/...` (imágenes, con su propio cubo), `/health` (la sonda del monitor; va cacheada) y `OPTIONS` (CORS).
2. **Tamaño del cuerpo**: `MAX_UPLOAD_BYTES` para todos y `MAX_ANONYMOUS_BODY_BYTES` sin una sesión válida (`413`; `411` si no declara longitud).
3. **Límites por cubo** (`RATE_LIMIT_MODE`), por IP en ventana fija de Redis (`helpers/RateLimit.py`):
   - `read` (GET/HEAD) y `write` (el resto de métodos): por minuto. Con un JWT de firma válida el límite es `RATE_LIMIT_AUTH_FACTOR` veces mayor y va en otro
     cubo: el personal del salón comparte la IP del local.
   - `booking-create`: `POST /booking/local/{id}` (la reserva pública, la que bloquea huecos), por IP y hora, con o sin token.
   - `login`: `POST /local/login` (la dueña y los peluqueros), por IP y hora: es lo único que frena adivinar contraseñas.
   - `files`: `/public/...`, con su propio cubo para que una página con muchas imágenes no gaste el de las lecturas.
   - Exentos: `/health`, `/version`, la documentación de OpenAPI y `OPTIONS`. Los endpoints de privacidad también entran (sus límites propios se suman).

Los modos son `off` (por defecto), `log` (cuenta y registra lo que bloquearía, sin bloquear: sirve para elegir los límites con tráfico real y para comprobar que
`TRUSTED_PROXIES` da la IP del cliente y no la del proxy) y `enforce` (responde `429` con `Retry-After`). Si Redis falla, deja pasar (con un error en el log): las
lecturas públicas no pueden caerse por el limitador.
"""
import re

from flask import g as request_state, request
from flask_jwt_extended import decode_token
from flask_smorest import abort

import globals as g
from globals import log
from helpers import RateLimit

BOOKING_CREATE = re.compile(r'/api/v[^/]+/booking/local/[^/]+/?')
EXEMPT_EXACT = ('/health', '/version', '/openapi.json')
EXEMPT_PREFIXES = ('/swagger',)
LOGIN = re.compile(r'/api/v[^/]+/local/login/?')
MODES = ('off', 'log', 'enforce')
FLOOD_WINDOW_SECONDS = 10
_VALID_TOKEN = 'booking.valid_token'  # en el `environ` de la petición: `flask.g` puede compartirse entre peticiones (tests)


def classify(method: str, path: str):
    """Cubo de la petición o `None` si no se limita."""
    if method == 'OPTIONS' or path in EXEMPT_EXACT or path.startswith(EXEMPT_PREFIXES):
        return None
    if path.startswith('/public/'):
        return 'files'
    if method == 'POST' and BOOKING_CREATE.fullmatch(path):
        return 'booking-create'
    if method == 'POST' and LOGIN.fullmatch(path):
        return 'login'
    return 'read' if method in ('GET', 'HEAD') else 'write'


def limits_for(bucket: str, authenticated: bool):
    """`(límite, ventana en segundos)` del cubo; 0 desactiva ese cubo."""
    factor = max(1, g.RATE_LIMIT_AUTH_FACTOR) if authenticated and bucket in ('read', 'write') else 1
    table = {'read': (g.RATE_LIMIT_PUBLIC_READ_PER_MINUTE * factor, 60), 'write': (g.RATE_LIMIT_PUBLIC_WRITE_PER_MINUTE * factor, 60),
             'booking-create': (g.RATE_LIMIT_BOOKING_CREATE_PER_HOUR, 3600), 'login': (g.RATE_LIMIT_LOGIN_PER_HOUR, 3600), 'files': (g.RATE_LIMIT_FILES_PER_MINUTE, 60)}
    return table[bucket]


def _normalize_mode(raw) -> str:
    value = (raw or 'off').strip().lower()
    return value if value in MODES else 'off'  # un valor desconocido nunca bloquea a nadie


def mode() -> str:
    return _normalize_mode(g.RATE_LIMIT_MODE)


def flood_mode() -> str:
    return _normalize_mode(g.RATE_LIMIT_FLOOD_MODE)


def has_valid_token() -> bool:
    """La cabecera `Authorization` lleva un JWT con firma y caducidad válidas. **No consulta la BD** (se decide antes de poder rechazar): la revocación la sigue
    comprobando cada endpoint, así que esto solo da más margen de peticiones y de tamaño, nunca acceso."""
    cached = request.environ.get(_VALID_TOKEN)
    if cached is None:
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        cached = False
        if scheme == 'Bearer' and token:
            try:
                decode_token(token)
                cached = True
            except Exception:
                cached = False
        request.environ[_VALID_TOKEN] = cached
    return cached


def _reject(name: str, current: str, key: str, verdict, **extra) -> bool:
    """Registra el rechazo (una línea por IP, cubo y minuto: bajo ataque el limitador no debe llenar el disco) y dice si hay que responder `429`."""
    if RateLimit.hit('ratelimit-log', f'{name}|{key}', 1, 60, fail_open=True).allowed:
        log('Request over the rate limit.' if current == 'enforce' else 'Request over the rate limit (log mode: not blocked).', level='WARNING',
            event='ratelimit.limited' if current == 'enforce' else 'ratelimit.would_limit', bucket=name, method=request.method, retry_after=verdict.retry_after, **extra)
    return current == 'enforce'


def _too_many_requests(verdict):
    abort(429, message='Demasiadas peticiones. Inténtalo de nuevo en unos segundos.', headers={'Retry-After': str(verdict.retry_after)})


def check_flood():
    """Gancho `before_request`: el techo anti-flood."""
    current = flood_mode()
    if current == 'off' or request.method == 'OPTIONS' or request.path == '/health' or request.path.startswith('/public/'):
        return None
    limit = g.RATE_LIMIT_FLOOD_PER_10_SECONDS
    if limit <= 0:
        return None
    ip = RateLimit.ip_key(request.remote_addr)
    verdict = RateLimit.hit('ip-flood', ip, limit, FLOOD_WINDOW_SECONDS, fail_open=True)
    if verdict.allowed:
        return None
    # La línea del rechazo lleva la IP porque estas peticiones no dejan `http.request`.
    if _reject('ip-flood', current, ip, verdict, ip=request.remote_addr):
        request_state.log_done = True  # ver helpers/RequestLogging.py: sin una línea por petición rechazada
        _too_many_requests(verdict)
    return None


def check_body_size():
    """Gancho `before_request`: tope de tamaño antes de leer el cuerpo."""
    length = request.content_length
    chunked = length is None and 'chunked' in request.headers.get('Transfer-Encoding', '').lower()
    if g.MAX_UPLOAD_BYTES > 0 and (length or 0) > g.MAX_UPLOAD_BYTES:
        abort(413, message='The request body is too large.')
    anonymous = g.MAX_ANONYMOUS_BODY_BYTES
    if anonymous > 0 and (chunked or (length or 0) > anonymous) and not has_valid_token():
        if chunked:
            abort(411, message='The request must declare its Content-Length.')
        abort(413, message='The request body is too large.')
    return None


def check_request():
    """Gancho `before_request`. Devuelve `None` (sigue) o aborta con `429` en modo `enforce`."""
    current = mode()
    if current == 'off':
        return None
    bucket = classify(request.method, request.path)
    if bucket is None:
        return None
    authenticated = bucket in ('read', 'write') and has_valid_token()
    limit, window = limits_for(bucket, authenticated)
    if limit <= 0:
        return None
    name = f'ip-{bucket}-auth' if authenticated else f'ip-{bucket}'
    ip = RateLimit.ip_key(request.remote_addr)
    verdict = RateLimit.hit(name, ip, limit, window, fail_open=True)
    if verdict.allowed:
        return None
    if _reject(name, current, ip, verdict):
        _too_many_requests(verdict)
    return None


def register_rate_limits(app) -> None:
    app.before_request(check_flood)
    app.before_request(check_body_size)
    app.before_request(check_request)
