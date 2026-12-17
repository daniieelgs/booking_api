"""Una línea `http.request` por petición (todos los endpoints, con o sin `@log_route`) y el `uuid` del flujo (#216).

- `before_request`: genera el `uuid` del flujo en el servidor (nunca se acepta uno del cliente) y lo fija en el contexto de log: todo
  log posterior de la petición, y las tareas de Celery que encole, lo llevan sin pasarlo a mano.
- `after_request`: devuelve el `uuid` en la cabecera `X-Request-ID` (también en los errores) para que el frontend o el salón puedan
  citarlo en una incidencia, y escribe la línea con método, ruta (plantilla, sin ids), estado y duración.
- Nunca vuelca cuerpos ni cabeceras: ver `helpers/LogSanitizer.py`.
"""
import re
import time

from flask import g, request

from helpers import RequestMetrics, StructuredLog
from helpers.LogSanitizer import redact_text
from helpers.security import generateUUID
from globals import log

_ID_SHAPE = re.compile(r'[0-9a-fA-F]{32}')  # id de local (uuid hex). El JWT ya viene verificado; esto descarta otras identidades (el token de usuario lleva el id numérico de la reserva)
REQUEST_ID_HEADER = 'X-Request-ID'
QUIET_ROUTES = ('/health',)  # consultas frecuentes de sondeo: DEBUG si salen bien


def route_template(req=None) -> str:
    """Plantilla de la ruta (`/api/v1/booking/<int:booking_id>`), nunca la URL real: sin ids, tokens ni datos de bots."""
    req = req or request
    rule = getattr(req, 'url_rule', None)
    return rule.rule if rule is not None else 'unmatched'


def level_for_status(status: int, method: str, route: str) -> str:
    if status >= 500:
        return 'ERROR'
    if status in (401, 403, 429):
        return 'WARNING'
    if method == 'OPTIONS' or (status < 400 and route in QUIET_ROUTES):
        return 'DEBUG'
    return 'INFO'


def _local_id():
    """Local de la petición: el de la ruta (`/booking/local/<local_id>`) o, si hay JWT verificado, su identidad (el id del local: 32 caracteres
    hexadecimales). Antes solo se aceptaba una identidad numérica y las peticiones del backoffice, que son casi toda la carga, salían sin local (#225)."""
    value = (request.view_args or {}).get('local_id')
    if value is not None:
        return value
    try:
        from flask_jwt_extended import get_jwt
        sub = get_jwt().get('sub')
        return sub if isinstance(sub, (int, str)) and not isinstance(sub, bool) and _ID_SHAPE.fullmatch(str(sub)) else None
    except Exception:  # sin JWT verificado en esta petición
        return None


def _log_request(status: int, response=None) -> None:
    if g.get('log_done'):
        return
    g.log_done = True
    started = g.get('log_start')
    route = route_template()
    data = {'auth': 'present' if request.headers.get('Authorization') else 'none'}
    if request.content_length:
        data['request_bytes'] = request.content_length
    if response is not None and response.content_length is not None:
        data['response_bytes'] = response.content_length
    data.update(RequestMetrics.snapshot())  # db_ms y db_queries: lo que la petición pasó en la BD (alimenta la telemetría, #225)
    if response is not None and status >= 400 and response.is_json:
        body = response.get_json(silent=True)
        message = body.get('message') if isinstance(body, dict) else None
        if isinstance(message, str):
            data['error_message'] = redact_text(message)[:300]
    log(f'{request.method} {route} -> {status}', level=level_for_status(status, request.method, route), event='http.request',
        method=request.method, route=route, status=status,
        duration_ms=round((time.perf_counter() - started) * 1000, 1) if started is not None else None,
        local_id=_local_id(), ip=request.remote_addr, data=data)


def register_request_logging(app) -> None:
    RequestMetrics.install()
    @app.before_request
    def _start_flow():
        g.pop('log_done', None)  # el estado es por petición: con un contexto de aplicación compartido (tests) no puede arrastrarse de la anterior
        RequestMetrics.reset()
        g.log_uuid = generateUUID()
        g.log_start = time.perf_counter()
        g.log_token = StructuredLog.bind(uuid=g.log_uuid)

    @app.after_request
    def _finish_flow(response):
        try:
            if g.get('log_uuid'):
                response.headers[REQUEST_ID_HEADER] = g.log_uuid
            _log_request(response.status_code, response)
        except Exception as e:  # el log nunca rompe una respuesta
            print(f'Error logging request: {e}')
        return response

    @app.teardown_request
    def _end_flow(exc):
        try:
            if exc is not None:  # la excepción se propagó (modo test/debug): after_request no corrió
                _log_request(500)
        finally:
            token = g.pop('log_token', None)
            if token is not None:
                StructuredLog.reset(token)
