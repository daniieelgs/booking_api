"""Límites de peticiones por IP para los endpoints públicos (#204). Contrato y despliegue en `docs/rate-limits.md`.

Un único gancho `before_request` clasifica cada petición y cuenta contra el limitador de Redis (`helpers/RateLimit.py`, ventana fija):

- `read` (GET/HEAD) y `write` (el resto de métodos): por IP y minuto. Con cabecera `Authorization` el límite es `RATE_LIMIT_AUTH_FACTOR` veces mayor y va en otro
  cubo: el personal del salón comparte la IP del local, pero esa cabecera no demuestra nada (los endpoints públicos la ignoran), así que nunca desactiva el límite.
- `booking-create`: `POST /booking/local/{id}` (la reserva pública, la que bloquea huecos), por IP y hora, sin distinguir la cabecera.
- `login`: `POST /local/login` (la dueña y los peluqueros), por IP y hora, sin distinguir la cabecera: es lo único que frena adivinar contraseñas.
- `files`: `/public/...` (imágenes), con su propio cubo para que una página con muchas imágenes no gaste el de las lecturas.
- Exentos: `/health`, `/version`, la documentación de OpenAPI, y las respuestas `OPTIONS` (CORS). Los endpoints de privacidad también entran (sus límites propios por IP y correo se suman a estos).

`RATE_LIMIT_MODE`: `off` (por defecto), `log` (cuenta y registra lo que bloquearía, sin bloquear: sirve para elegir los límites con tráfico real y para comprobar que
`TRUSTED_PROXIES` da la IP del cliente y no la del proxy) o `enforce` (responde `429` con `Retry-After`). Si Redis falla, deja pasar (con un error en el log): las
lecturas públicas no pueden caerse por el limitador.
"""
import re

from flask import request
from flask_smorest import abort

import globals as g
from globals import log
from helpers import RateLimit

BOOKING_CREATE = re.compile(r'/api/v[^/]+/booking/local/[^/]+/?')
EXEMPT_EXACT = ('/health', '/version', '/openapi.json')
EXEMPT_PREFIXES = ('/swagger',)
LOGIN = re.compile(r'/api/v[^/]+/local/login/?')
MODES = ('off', 'log', 'enforce')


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


def mode() -> str:
    value = (g.RATE_LIMIT_MODE or 'off').strip().lower()
    return value if value in MODES else 'off'  # un valor desconocido nunca bloquea a nadie


def check_request():
    """Gancho `before_request`. Devuelve `None` (sigue) o aborta con `429` en modo `enforce`."""
    current = mode()
    if current == 'off':
        return None
    bucket = classify(request.method, request.path)
    if bucket is None:
        return None
    authenticated = bool(request.headers.get('Authorization'))
    limit, window = limits_for(bucket, authenticated)
    if limit <= 0:
        return None
    name = f'ip-{bucket}-auth' if authenticated and bucket in ('read', 'write') else f'ip-{bucket}'
    ip = RateLimit.ip_key(request.remote_addr)
    verdict = RateLimit.hit(name, ip, limit, window, fail_open=True)
    if verdict.allowed:
        return None
    # Una línea por IP, cubo y minuto: bajo ataque, el limitador no debe llenar el log (la línea `http.request` de cada 429 ya queda registrada).
    if RateLimit.hit('ratelimit-log', f'{name}|{ip}', 1, 60, fail_open=True).allowed:
        log('Request over the rate limit.' if current == 'enforce' else 'Request over the rate limit (log mode: not blocked).', level='WARNING',
            event='ratelimit.limited' if current == 'enforce' else 'ratelimit.would_limit', bucket=name, method=request.method, retry_after=verdict.retry_after)
    if current == 'enforce':
        abort(429, message='Demasiadas peticiones. Inténtalo de nuevo en unos segundos.', headers={'Retry-After': str(verdict.retry_after)})
    return None


def register_rate_limits(app) -> None:
    app.before_request(check_request)
