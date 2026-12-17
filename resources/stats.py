import json
import time

from flask import Response
from flask.views import MethodView
from flask_jwt_extended import get_jwt, get_jwt_identity, jwt_required
from flask_smorest import Blueprint, abort
from sqlalchemy.exc import SQLAlchemyError

import globals as g
from globals import LOCAL_ROLE, log
from helpers import RateLimit, Stats, StatsCache
from helpers.error.StatsError.InvalidStatsRequestException import InvalidStatsRequestException
from helpers.error.StatsError.StatsUnavailableException import StatsUnavailableException
from helpers.LoggingMiddleware import log_route
from models.local import LocalModel
from models.service import ServiceModel
from models.session_token import SessionTokenModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from schema import StatsCatalogSchema, StatsDashboardParams, StatsDashboardSchema, StatsQueryResultSchema, StatsQuerySchema

blp = Blueprint('stats', __name__, description='Estadísticas del local (solo lectura, desde el almacén de datos). Contrato: docs/stats-api.md.')

UNAVAILABLE = 'Statistics are temporarily unavailable.'


def _owner_local(_uuid=None) -> LocalModel:
    """El local del token, solo si la sesión es de local (`L`). El peluquero (`W`), el admin y un token sin local reciben 403."""
    local = LocalModel.query.get(get_jwt_identity())
    token = SessionTokenModel.query.get(get_jwt().get('token'))
    if local is None or token is None or token.user_session.user != LOCAL_ROLE:
        log('Statistics refused: the session is not a local owner.', uuid=_uuid, level='WARNING', event='app.message')
        abort(403, message='You are not allowed to see the statistics.')
    # Límite por local (todas sus sesiones y pestañas suman), no por IP (el salón comparte IP). Protege el Redis compartido con la cola de emails de un token que varíe filtros para llenar la caché (#265, #204).
    if g.RATE_LIMIT_STATS_PER_MINUTE > 0:
        verdict = RateLimit.hit('stats', local.id, g.RATE_LIMIT_STATS_PER_MINUTE, 60, fail_open=True)
        if not verdict.allowed:
            log('Statistics rate-limited.', uuid=_uuid, level='WARNING', event='ratelimit.limited', bucket='stats', local_id=local.id, retry_after=verdict.retry_after)
            abort(429, message='Demasiadas consultas seguidas. Espera unos segundos.', headers={'Retry-After': str(verdict.retry_after)})
    return local


def _check_worker(local_id, worker_id):
    """`worker_id` debe ser un peluquero del local (0 = sin asignar). Otro local o inexistente: 404, nunca datos del otro."""
    if worker_id in (None, 0):
        return
    found = (WorkGroupWorkerModel.query.join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
             .filter(WorkGroupWorkerModel.worker_id == worker_id, WorkGroupModel.local_id == local_id).first())
    if not found:
        abort(404, message='The worker does not exist.')


def _check_service(local_id, service_id):
    if service_id is None:
        return
    found = (ServiceModel.query.join(WorkGroupModel, WorkGroupModel.id == ServiceModel.work_group_id)
             .filter(ServiceModel.id == service_id, WorkGroupModel.local_id == local_id).first())
    if not found:
        abort(404, message='The service does not exist.')


def _warehouse_engine():
    """El almacén se lee con solo tener `WAREHOUSE_DATABASE_URI`. `WAREHOUSE_ENABLED` gobierna únicamente el ETL (quien escribe): así el secundario
    puede servir estadísticas leyendo el almacén del primario sin ejecutar un segundo ETL."""
    engine = Stats.engine()
    if engine is None:
        raise StatsUnavailableException()
    return engine


def _json(data: dict, cache_state: str) -> Response:
    return Response(json.dumps(data), status=200, mimetype='application/json', headers={'X-Stats-Cache': cache_state})


def _serve(kind: str, local_id: str, params: dict, version, compute, uuid, **log_fields):
    started = time.monotonic()
    data, state = StatsCache.fetch(kind, local_id, params, version, compute, uuid)
    if state == StatsCache.HIT and 'freshness' in data:
        data['freshness']['cached'] = True
    log('Statistics served.', uuid=uuid, event='stats.served', local_id=local_id, duration_ms=round((time.monotonic() - started) * 1000, 1),
        kind=kind, cache=state, **log_fields)
    return _json(data, state)


def _guarded(fn, uuid, local_id):
    """Traduce los errores de dominio y del almacén a su código; el almacén caído no toca la base operacional."""
    try:
        return fn()
    except InvalidStatsRequestException as e:
        log('Invalid statistics request.', uuid=uuid, level='WARNING', event='app.message', local_id=local_id, error=e)
        abort(422, message=str(e))
    except StatsUnavailableException as e:
        abort(503, message=str(e))
    except SQLAlchemyError as e:
        log('The data warehouse did not answer.', uuid=uuid, level='ERROR', event='stats.unavailable', local_id=local_id, error=e)
        abort(503, message=str(e) if g.DEBUG else UNAVAILABLE)


def _freshness(version):
    return {'warehouse_synced_at': version, 'cached': False}


@blp.route('/dashboard')
class StatsDashboard(MethodView):

    @log_route
    @blp.arguments(StatsDashboardParams, location='query')
    @blp.response(403, description='La sesión no es de un local (peluquero, admin) o no tiene permiso.')
    @blp.response(404, description='El peluquero no existe en el local.')
    @blp.response(422, description='Fecha, rango, sección o parámetro no válidos.')
    @blp.response(429, description='Demasiadas consultas seguidas del local (`RATE_LIMIT_STATS_PER_MINUTE`); lleva `Retry-After`.')
    @blp.response(503, description='El almacén de datos está apagado o no responde.')
    @blp.response(200, StatsDashboardSchema)
    @jwt_required(refresh=True)
    def get(self, params, _uuid=None):
        """
        Cuadro de mando del local en una sola petición: KPIs, evolución, estados, días de la semana, horas, servicios, peluqueros, mejores clientes y,
        si se piden, pares de servicios y recordatorios. Solo se calculan las secciones de `include`. Datos del almacén (como mucho unos 5 minutos
        por detrás, ver `freshness`); la cabecera `X-Stats-Cache` dice si salió de la caché.
        """
        local = _owner_local(_uuid)
        worker_id = params.get('worker_id')
        _check_worker(local.id, worker_id)

        def run():
            sections = Stats.parse_sections(params.get('include'))
            engine = _warehouse_engine()
            today = Stats.today_of(local.location)
            with engine.connect() as conn:
                version = Stats.warehouse_version(conn)
                rng, bucket, total_view = Stats.resolve_range(conn, local.id, params.get('datetime_init'), params.get('datetime_end'),
                                                              params.get('bucket'), today)
                compare = params.get('compare', 'none')
                normalized = {'init': rng.init.isoformat(), 'end': rng.end.isoformat(), 'bucket': bucket, 'worker_id': worker_id, 'today': today.isoformat(),
                              'compare': 'none' if total_view else compare, 'sections': sections}

                def compute():
                    data = Stats.build_dashboard(conn, local.id, rng, bucket, worker_id, today, sections, compare, total_view)
                    data['freshness'] = _freshness(version)
                    return data

                return _serve('dashboard', local.id, normalized, version, compute, _uuid, sections=sections)

        return _guarded(run, _uuid, local.id)


@blp.route('/query')
class StatsQuery(MethodView):

    @log_route
    @blp.arguments(StatsQuerySchema)
    @blp.response(403, description='La sesión no es de un local (peluquero, admin) o no tiene permiso.')
    @blp.response(404, description='El peluquero o el servicio del filtro no existe en el local.')
    @blp.response(422, description='Cuerpo no válido o combinación de métricas, agrupaciones y filtros no disponible (el mensaje lista las válidas).')
    @blp.response(503, description='El almacén de datos está apagado o no responde.')
    @blp.response(200, StatsQueryResultSchema)
    @jwt_required(refresh=True)
    def post(self, body, _uuid=None):
        """
        Consulta flexible con **lista cerrada** de métricas, agrupaciones (hasta 2) y filtros: sin SQL ni campos libres. Solo salen los grupos que tienen
        datos. Las combinaciones válidas están en `GET /stats/catalog`.
        """
        local = _owner_local(_uuid)
        filters = body.get('filters') or {}
        _check_worker(local.id, filters.get('worker_id'))
        _check_service(local.id, filters.get('service_id'))

        def run():
            Stats.validate_query(body)  # 422 con las combinaciones válidas antes de abrir el almacén
            engine = _warehouse_engine()
            today = Stats.today_of(local.location)
            group_by = body.get('group_by') or []
            with engine.connect() as conn:
                version = Stats.warehouse_version(conn)
                rng, _bucket, _total = Stats.resolve_range(conn, local.id, body.get('datetime_init'), body.get('datetime_end'),
                                                           'day' if 'day' in group_by else 'month', today)
                normalized = {'init': rng.init.isoformat(), 'end': rng.end.isoformat(), 'today': today.isoformat(), 'metrics': list(dict.fromkeys(body['metrics'])),
                              'group_by': group_by, 'filters': filters, 'order_by': body.get('order_by'),
                              'limit': min(body.get('limit') or g.STATS_QUERY_DEFAULT_ROWS, g.STATS_QUERY_MAX_ROWS)}

                def compute():
                    data = Stats.run_query(conn, local.id, body, today, rng)
                    data['freshness'] = _freshness(version)
                    return data

                return _serve('query', local.id, normalized, version, compute, _uuid, group_by=group_by, metrics=body['metrics'])

        return _guarded(run, _uuid, local.id)


@blp.route('/catalog')
class StatsCatalog(MethodView):

    @log_route
    @blp.response(403, description='La sesión no es de un local (peluquero, admin) o no tiene permiso.')
    @blp.response(503, description='El almacén de datos está apagado o no responde.')
    @blp.response(200, StatsCatalogSchema)
    @jwt_required(refresh=True)
    def get(self, _uuid=None):
        """
        Qué se puede pedir: secciones del dashboard, métricas, agrupaciones, filtros y combinaciones válidas de `/stats/query`, límites, el primer día con
        datos del local y hasta cuándo está sincronizado el almacén.
        """
        local = _owner_local(_uuid)

        def run():
            engine = _warehouse_engine()
            started = time.monotonic()
            with engine.connect() as conn:
                data = Stats.build_catalog(conn, local.id)
            log('Statistics served.', uuid=_uuid, event='stats.served', local_id=local.id, kind='catalog', cache=StatsCache.BYPASS,
                duration_ms=round((time.monotonic() - started) * 1000, 1))
            return _json(data, StatsCache.BYPASS)

        return _guarded(run, _uuid, local.id)
