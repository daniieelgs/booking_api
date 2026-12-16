"""Buscador de clientes del backoffice (#267). Solo personal del local (dueña o peluquero); la lógica está en `helpers/ClientSearch.py`."""
import time

from flask import request
from flask.views import MethodView
from flask_jwt_extended import get_jwt_identity, jwt_required
from flask_smorest import Blueprint, abort
from sqlalchemy.exc import SQLAlchemyError

import globals as g
from globals import LOCAL_ROLE, log
from helpers import ClientSearch, RateLimit
from db import rollback
from helpers.LoggingMiddleware import log_route
from resources.booking import staffSession
from schema import ClientDetailSchema, ClientHistoryParams, ClientSearchListSchema, ClientSearchParams

blp = Blueprint('client', __name__, description='Buscador de clientes del backoffice: nombre, correo o teléfono, sin rango de fechas.')


@blp.after_request
def _never_cache(response):
    """Son datos personales: ni el navegador ni un proxy deben guardarlos."""
    response.headers['Cache-Control'] = 'no-store'
    return response


def _database_failed(e, what, local_id, role, _uuid):
    """Un error de BD trae en su mensaje los parámetros de la consulta (el texto buscado): el log solo lleva el tipo de la excepción, sin `error=` ni traceback."""
    rollback()
    log(f'Client {what} failed with a database error.', uuid=_uuid, level='ERROR', event='client.search_failed', local_id=local_id, role=role, what=what, error_type=type(e).__name__)
    abort(500, message='No se pudo completar la consulta. Inténtalo de nuevo.')  # nunca `str(e)`, ni con DEBUG: llevaría el texto buscado


def _check_rate(local_id, role, worker_id, _uuid):
    verdict = RateLimit.hit('client-search', f'{local_id}|{role}|{worker_id or ""}', g.CLIENT_SEARCH_RATE_PER_MINUTE, 60, fail_open=True)
    if not verdict.allowed:
        log('Client search rate-limited.', uuid=_uuid, level='WARNING', event='client.search_rate_limited', local_id=local_id, role=role)
        abort(429, message='Demasiadas búsquedas seguidas. Espera unos segundos.', headers={'Retry-After': str(verdict.retry_after)})


@blp.route('search')
class ClientSearchResource(MethodView):

    @log_route
    @blp.arguments(ClientSearchParams)
    @blp.response(500, description='Falló la consulta a la base de datos (el mensaje nunca incluye el texto buscado).')
    @blp.response(429, description='Demasiadas búsquedas por minuto en esta sesión (`CLIENT_SEARCH_RATE_PER_MINUTE`). Lleva `Retry-After`.')
    @blp.response(422, description='Menos de 3 caracteres, demasiado largo, `limit` fuera de rango o cursor no válido.')
    @blp.response(403, description='La sesión no es de personal del local.')
    @blp.response(200, ClientSearchListSchema)
    @jwt_required(refresh=True)
    def post(self, params, _uuid=None):
        """
        Busca clientes por nombre, correo o teléfono, **sin rango de fechas**, y devuelve un resumen por cliente (nombre, correo, teléfono, nº de visitas, última visita y
        próxima reserva), de la visita más reciente a la más antigua, con paginación por cursor. Es un `POST` con el texto en el cuerpo a propósito: así no queda en los registros de acceso del servidor web ni en el historial del navegador. La dueña ve a todos los clientes del local; un peluquero, solo a los clientes
        con reservas suyas y los datos que salen de ellas. El texto buscado no se guarda en ningún log.
        """
        role, worker_id = staffSession(request, _uuid)
        local_id = get_jwt_identity()
        _check_rate(local_id, role, worker_id, _uuid)
        started = time.perf_counter()
        try:
            page = ClientSearch.search(local_id, worker_id, params['q'], params['limit'], params.get('cursor'))
        except (ValueError, ClientSearch.InvalidCursor) as e:
            abort(422, message=str(e))
        except SQLAlchemyError as e:
            _database_failed(e, 'search', local_id, role, _uuid)
        log('Client search.', uuid=_uuid, event='client.searched', local_id=local_id, role=role, worker_id=worker_id, field=page.field, query_length=len(params['q'].strip()),
            results=len(page.clients), more=page.next_cursor is not None, duration_ms=round((time.perf_counter() - started) * 1000, 1))
        return {'clients': [c.as_dict() for c in page.clients], 'next_cursor': page.next_cursor, 'field': page.field}


@blp.route('<int:client_id>')
class ClientDetailResource(MethodView):

    @log_route
    @blp.arguments(ClientHistoryParams, location='query')
    @blp.response(500, description='Falló la consulta a la base de datos.')
    @blp.response(429, description='Demasiadas peticiones por minuto en esta sesión.')
    @blp.response(422, description='`limit` fuera de rango o cursor no válido.')
    @blp.response(404, description='El cliente no existe para este local.')
    @blp.response(403, description='La sesión no es de personal del local, o es un peluquero y el cliente no tiene reservas suyas.')
    @blp.response(200, ClientDetailSchema)
    @jwt_required(refresh=True)
    def get(self, params, client_id, _uuid=None):
        """
        Ficha de un cliente: su resumen y su historial de reservas (la más reciente primero), paginado por cursor. Un peluquero solo ve las reservas que son suyas.
        """
        role, worker_id = staffSession(request, _uuid)
        local_id = get_jwt_identity()
        _check_rate(local_id, role, worker_id, _uuid)
        started = time.perf_counter()
        workers = ClientSearch.scope_worker_ids(local_id, worker_id)
        scope = ClientSearch.client_in_scope(local_id, client_id, workers)
        if scope is None or (scope == 'other_scope' and role == LOCAL_ROLE):
            abort(404, message=f'The client [{client_id}] was not found.')
        if scope == 'other_scope':
            log(f"Client '{client_id}': a worker asked for a client without bookings of their own.", uuid=_uuid, level='WARNING')
            abort(403, message=f'You are not allowed to get the client [{client_id}].')
        try:
            page = ClientSearch.history(local_id, client_id, workers, params['limit'], params.get('cursor'))
        except ClientSearch.InvalidCursor as e:
            abort(422, message=str(e))
        except SQLAlchemyError as e:
            _database_failed(e, 'view', local_id, role, _uuid)
        log('Client viewed.', uuid=_uuid, event='client.viewed', local_id=local_id, client_id=client_id, role=role, worker_id=worker_id, results=len(page.bookings),
            duration_ms=round((time.perf_counter() - started) * 1000, 1))
        return {'client': page.summary.as_dict(), 'bookings': page.bookings, 'next_cursor': page.next_cursor}
