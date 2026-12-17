"""API de estadísticas (#246) por HTTP: autenticación y rol (401/403), aislamiento entre locales (404), validación (422), almacén apagado o caído (503),
caché con *single-flight*, cabeceras, logs sin datos personales y el contrato de la respuesta. El almacén es un SQLite en memoria llenado por el ETL real."""
import datetime
import json
from unittest import mock

import redis
from flask_testing import TestCase
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

import globals as g
from app import create_app, db
from helpers import Stats, StatsCache
from helpers.security import generateTokens
from helpers.WarehouseEtl import create_schema, run_etl
from helpers.WarehouseSchema import etl_state
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.user_session import UserSessionModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.config_test import config_test
from tests.unit.log_support import capture_logs

A, B = 'a' * 32, 'b' * 32
TODAY = datetime.date(2030, 6, 15)
NOW = datetime.datetime(2030, 6, 15, 10, 0)
URL = '/api/v1/stats'
DONE, CONFIRMED, CANCELLED = 3, 2, 4


class FakeRedis:
    """Lo mínimo de Redis que usa la caché: get, set NX EX, setex y delete."""

    def __init__(self):
        self.data = {}
        self.fail = False

    def get(self, key):
        if self.fail:
            raise redis.ConnectionError('down')
        return self.data.get(key)

    def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise redis.ConnectionError('down')
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def setex(self, key, ttl, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)

    def exists(self, key):
        return int(key in self.data)


class StatsApiCase(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.session.remove()
        db.drop_all()  # un setUp anterior roto no debe contaminar a los demás
        db.create_all()
        self.addCleanup(self.cleanup_db)
        config_test.config(db=db)
        self.dw = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        create_schema(self.dw)
        for patcher in (mock.patch.object(Stats, 'engine', return_value=self.dw), mock.patch.object(g, 'WAREHOUSE_ENABLED', False),  # como el secundario
                        mock.patch.object(Stats, 'today_of', return_value=TODAY), mock.patch.object(g, 'WAREHOUSE_PAUSE_MS', 0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ids = {}
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid', password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            worker = WorkerModel(name='Eva', last_name='Flores')
            db.session.add_all([group, worker])
            db.session.flush()
            db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
            service = ServiceModel(name='Corte', duration=30, price=15.0, work_group_id=group.id)
            db.session.add(service)
            db.session.flush()
            client = ClientModel(local_id=local_id, phone_norm='34600000001' if local_id == A else '34600000002', datetime_created=NOW)
            db.session.add(client)
            db.session.flush()
            self.ids[local_id] = {'worker': worker.id, 'service': service.id, 'client': client.id}
        if not UserSessionModel.query.filter_by(user=g.WORKER_ROLE).first():
            db.session.add(UserSessionModel(user=g.WORKER_ROLE, name='Worker'))
        db.session.commit()
        self.book(A, datetime.date(2030, 6, 3), DONE, name='Cliente Secreto')
        self.book(A, datetime.date(2030, 6, 10), DONE, name='Cliente Secreto')
        self.book(A, datetime.date(2030, 6, 12), CANCELLED, name='Cliente Secreto')
        self.book(B, datetime.date(2030, 6, 4), CONFIRMED, name='Otro Local')
        run_etl(self.dw, now=NOW)
        self.token = {A: self.bearer(A), B: self.bearer(B)}
        self.worker_token = self.bearer(A, worker=True)

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()
        if hasattr(self, 'dw'):
            self.dw.dispose()

    def book(self, local_id, day, status, name):
        init = datetime.datetime.combine(day, datetime.time(10))
        booking = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=30), status_id=status, client_name=name,
                               client_tlf='600111222', client_email='secreto@example.com', comment='no copiar', worker_id=self.ids[local_id]['worker'],
                               client_id=self.ids[local_id]['client'], datetime_created=init - datetime.timedelta(days=2), datetime_updated=init)
        db.session.add(booking)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=self.ids[local_id]['service'], booking_id=booking.id))
        db.session.commit()

    def bearer(self, local_id, worker=False):
        kwargs = {'user_role': g.WORKER_ROLE, 'user_id': self.ids[local_id]['worker']} if worker else {}
        return {'Authorization': f'Bearer {generateTokens(local_id, local_id, **kwargs)}'}

    def get(self, path, headers, **params):
        return self.client.get(URL + path, headers=headers, query_string=params)

    def post(self, path, headers, body):
        return self.client.post(URL + path, headers=headers, data=json.dumps(body), content_type='application/json')


class TestAuthentication(StatsApiCase):

    def test_every_endpoint_needs_a_token(self):
        self.assertEqual(self.client.get(f'{URL}/dashboard').status_code, 401)
        self.assertEqual(self.client.get(f'{URL}/catalog').status_code, 401)
        self.assertEqual(self.client.post(f'{URL}/query', data='{"metrics": ["bookings"]}', content_type='application/json').status_code, 401)

    def test_a_worker_session_gets_403_everywhere(self):
        self.assertEqual(self.get('/dashboard', self.worker_token).status_code, 403)
        self.assertEqual(self.get('/catalog', self.worker_token).status_code, 403)
        self.assertEqual(self.post('/query', self.worker_token, {'metrics': ['bookings']}).status_code, 403)

    def test_an_access_token_or_the_admin_token_is_not_accepted(self):
        admin = {'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'}
        self.assertIn(self.get('/dashboard', admin).status_code, (401, 403, 422))
        self.assertNotEqual(self.get('/dashboard', admin).status_code, 200)

    def test_a_token_of_a_deleted_local_gets_403(self):
        headers = self.bearer(A)
        db.session.query(LocalModel).filter_by(id=A).delete()
        db.session.commit()
        self.assertEqual(self.get('/dashboard', headers).status_code, 403)


class TestDashboard(StatsApiCase):

    def dash(self, local=A, **params):
        params.setdefault('datetime_init', '2030-06-01')
        params.setdefault('datetime_end', '2030-06-30')
        return self.get('/dashboard', self.token[local], **params)

    def test_default_sections_and_the_shape_of_the_contract(self):
        r = self.dash()
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(set(r.json), {'range', 'freshness', *Stats.DEFAULT_SECTIONS})
        self.assertEqual(r.json['range'], {'datetime_init': '2030-06-01', 'datetime_end': '2030-06-30', 'bucket': 'day', 'worker_id': None})
        k = r.json['kpis']
        self.assertEqual((k['total'], k['active'], k['cancelled'], k['revenue']), (3, 2, 1, 30.0))
        self.assertEqual(len(r.json['series']), 30)
        self.assertEqual(r.json['statuses'], {'C': 0, 'P': 0, 'D': 2, 'X': 1, 'N': 0})
        self.assertEqual(r.headers['X-Stats-Cache'], 'BYPASS')
        self.assertIsNotNone(r.json['freshness']['warehouse_synced_at'])
        self.assertFalse(r.json['freshness']['cached'])

    def test_include_calculates_and_returns_only_what_is_asked(self):
        r = self.dash(include='kpis,service_pairs,reminders')
        self.assertEqual(set(r.json), {'range', 'freshness', 'kpis', 'service_pairs', 'reminders'})

    def test_the_origins_section_is_opt_in_and_lists_the_creators_of_the_active_bookings(self):
        self.assertNotIn('origins', self.dash().json)
        r = self.dash(include='origins')
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(set(r.json), {'range', 'freshness', 'origins'})
        self.assertEqual({o['origin'] for o in r.json['origins']}, {'W'})  # las reservas del test se crearon como web (valor por defecto)

    def test_compare_previous_adds_the_previous_month_and_total_view_ignores_it(self):
        r = self.dash(compare='previous', include='kpis')
        self.assertEqual((r.json['compare']['range']['rule'], r.json['compare']['kpis']['total']), ('previous_month', 0))
        total = self.get('/dashboard', self.token[A], compare='previous', include='kpis')  # sin datetime_init = «Total»
        self.assertEqual(total.status_code, 200)
        self.assertNotIn('compare', total.json)

    def test_bucket_month_and_the_worker_filter(self):
        r = self.dash(bucket='month', worker_id=self.ids[A]['worker'], include='series,kpis')
        self.assertEqual([p['key'] for p in r.json['series']], ['2030-06'])
        self.assertEqual(r.json['kpis']['active'], 2)
        self.assertEqual(self.dash(worker_id=0, include='kpis').json['kpis']['active'], 0)

    def test_top_clients_show_a_name_and_nothing_that_identifies_the_person(self):
        r = self.dash(include='top_clients')
        self.assertEqual(r.json['top_clients'], [{'name': 'Cliente Secreto', 'count': 2, 'revenue': 30.0, 'last_day': '2030-06-10'}])
        self.assertNotIn('600111222', r.get_data(as_text=True))
        self.assertNotIn('secreto@example.com', r.get_data(as_text=True))

    def test_each_local_only_sees_its_own_numbers(self):
        self.assertEqual(self.dash(local=B, include='kpis').json['kpis']['total'], 1)
        self.assertEqual(self.dash(local=B, include='top_clients').json['top_clients'][0]['name'], 'Otro Local')
        self.assertEqual(self.dash(local=A, include='kpis').json['kpis']['total'], 3)

    def test_a_worker_of_another_local_is_404_and_unassigned_zero_is_accepted(self):
        self.assertEqual(self.dash(local=B, worker_id=self.ids[A]['worker']).status_code, 404)
        self.assertEqual(self.dash(local=A, worker_id=self.ids[B]['worker']).status_code, 404)
        self.assertEqual(self.dash(worker_id=999999).status_code, 404)
        self.assertEqual(self.dash(worker_id=0).status_code, 200)

    def test_invalid_requests_are_422(self):
        for params in ({'include': 'kpis,nope'}, {'datetime_init': 'ayer'}, {'datetime_init': '2030-06-30', 'datetime_end': '2030-06-01'},
                       {'bucket': 'week'}, {'compare': 'next'}, {'worker_id': -1}, {'datetime_init': '2030-01-01', 'datetime_end': '2031-12-31', 'bucket': 'day'}):
            with self.subTest(params=params):
                self.assertEqual(self.dash(**{**{'datetime_init': '2030-06-01', 'datetime_end': '2030-06-30'}, **params}).status_code, 422, params)

    def test_extreme_dates_are_422_not_500(self):
        for params in ({'datetime_init': '0001-01-01', 'datetime_end': '0001-01-31', 'compare': 'previous'},
                       {'datetime_init': '9990-01-01', 'datetime_end': '9999-12-31', 'bucket': 'month'},
                       {'datetime_init': '2030-01-01', 'datetime_end': '2101-01-01', 'bucket': 'month'}):
            with self.subTest(params=params):
                self.assertEqual(self.get('/dashboard', self.token[A], **params).status_code, 422)

    def test_the_default_end_is_sixty_days_ahead_and_the_default_start_the_first_booking(self):
        r = self.get('/dashboard', self.token[A], include='kpis')
        self.assertEqual((r.json['range']['datetime_init'], r.json['range']['datetime_end'], r.json['range']['bucket']), ('2030-06-03', '2030-08-14', 'month'))


class TestQueryEndpoint(StatsApiCase):

    def test_a_valid_query_returns_columns_rows_labels_and_freshness(self):
        r = self.post('/query', self.token[A], {'datetime_init': '2030-06-01', 'datetime_end': '2030-06-30', 'metrics': ['bookings', 'revenue'],
                                                'group_by': ['month', 'service']})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(r.json['columns'], ['month', 'service', 'bookings', 'revenue'])
        self.assertEqual(r.json['rows'], [['2030-06', self.ids[A]['service'], 2, 30.0]])
        self.assertEqual(r.json['labels']['service'], {str(self.ids[A]['service']): 'Corte'})
        self.assertEqual((r.json['total_rows'], r.json['truncated']), (1, False))
        self.assertIn('freshness', r.json)

    def test_unsupported_combinations_are_422_and_list_the_valid_ones(self):
        r = self.post('/query', self.token[A], {'metrics': ['revenue'], 'group_by': ['hour']})
        self.assertEqual(r.status_code, 422)
        self.assertIn('Valid ones', r.json['message'])

    def test_the_closed_lists_are_enforced_by_the_schema(self):
        for body in ({'metrics': ['bookings; DROP TABLE booking']}, {'metrics': ['bookings'], 'group_by': ['client_name']}, {'metrics': []}, {},
                     {'metrics': ['bookings'], 'filters': {'phone': '600'}}, {'metrics': ['bookings'], 'group_by': ['day', 'worker', 'service']},
                     {'metrics': ['bookings'], 'limit': 0}, {'metrics': ['bookings'], 'filters': {'status': ['C'] * 6}},
                     {'metrics': ['bookings'], 'filters': {'worker_id': 2**40}}, {'metrics': ['bookings'], 'datetime_init': '0001-01-01'}, {'metrics': ['bookings'], 'order_by': {'metric': 'revenue', 'direction': 'sideways'}}):
            with self.subTest(body=body):
                self.assertEqual(self.post('/query', self.token[A], body).status_code, 422)

    def test_filters_of_another_local_are_404(self):
        self.assertEqual(self.post('/query', self.token[B], {'metrics': ['bookings'], 'filters': {'worker_id': self.ids[A]['worker']}}).status_code, 404)
        self.assertEqual(self.post('/query', self.token[B], {'metrics': ['bookings'], 'filters': {'service_id': self.ids[A]['service']}}).status_code, 404)
        ok = self.post('/query', self.token[A], {'metrics': ['bookings'], 'filters': {'service_id': self.ids[A]['service']}, 'datetime_init': '2030-06-01',
                                                  'datetime_end': '2030-06-30'})
        self.assertEqual((ok.status_code, ok.json['rows']), (200, [[2]]))

    def test_a_range_too_long_for_group_by_day_is_422(self):
        r = self.post('/query', self.token[A], {'metrics': ['bookings'], 'group_by': ['day'], 'datetime_init': '2020-01-01', 'datetime_end': '2030-01-01'})
        self.assertEqual(r.status_code, 422)


class TestCatalogEndpoint(StatsApiCase):

    def test_catalog_lists_what_can_be_asked(self):
        r = self.get('/catalog', self.token[A])
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.json['first_day'], r.json['dashboard']['sections'], r.json['query']['metrics']),
                         ('2030-06-03', list(Stats.SECTIONS), list(Stats.METRICS)))
        self.assertTrue(r.json['query']['combinations'])

    def test_catalog_of_another_local_has_its_own_first_day(self):
        self.assertEqual(self.get('/catalog', self.token[B]).json['first_day'], '2030-06-04')


class TestWarehouseUnavailable(StatsApiCase):

    def test_the_etl_switch_does_not_gate_the_api_so_a_server_that_only_reads_the_warehouse_can_serve(self):
        for enabled in (False, True):
            with mock.patch.object(g, 'WAREHOUSE_ENABLED', enabled):
                for r in (self.get('/dashboard', self.token[A], datetime_init='2030-06-01', datetime_end='2030-06-30'), self.get('/catalog', self.token[A]),
                          self.post('/query', self.token[A], {'metrics': ['bookings']})):
                    self.assertEqual(r.status_code, 200, enabled)

    def test_no_warehouse_uri_is_503_on_every_endpoint(self):
        with mock.patch.object(Stats, 'engine', return_value=None):
            for r in (self.get('/dashboard', self.token[A]), self.get('/catalog', self.token[A]), self.post('/query', self.token[A], {'metrics': ['bookings']})):
                self.assertEqual(r.status_code, 503)

    def test_a_warehouse_failure_is_503_without_internal_details(self):
        boom = OperationalError('SELECT secret FROM booking_dw.sum_day', {}, Exception('connection to host 10.0.0.9 refused'))
        with mock.patch.object(Stats, 'build_dashboard', side_effect=boom), mock.patch.object(g, 'DEBUG', False), capture_logs() as logs:
            r = self.get('/dashboard', self.token[A], datetime_init='2030-06-01', datetime_end='2030-06-30')
            self.assertEqual(r.status_code, 503)
            self.assertNotIn('10.0.0.9', r.get_data(as_text=True))
            self.assertNotIn('secret', r.get_data(as_text=True))
            self.assertTrue(logs.entries(event='stats.unavailable'))

    def test_the_booking_endpoints_keep_working_when_the_warehouse_is_down(self):
        with mock.patch.object(Stats, 'engine', return_value=None):
            self.assertEqual(self.client.get('/health').status_code, 200)


class TestCache(StatsApiCase):

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        patcher = mock.patch.object(StatsCache, 'create_redis_connection', return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def dash(self, **params):
        return self.get('/dashboard', self.token[A], datetime_init='2030-06-01', datetime_end='2030-06-30', include='kpis', **params)

    def test_second_identical_request_is_a_hit_with_cached_true_and_the_same_numbers(self):
        first, second = self.dash(), self.dash()
        self.assertEqual((first.headers['X-Stats-Cache'], second.headers['X-Stats-Cache']), ('MISS', 'HIT'))
        self.assertEqual((first.json['freshness']['cached'], second.json['freshness']['cached']), (False, True))
        self.assertEqual(first.json['kpis'], second.json['kpis'])

    def test_a_different_request_or_local_is_a_different_entry(self):
        self.dash()
        self.assertEqual(self.dash(bucket='month').headers['X-Stats-Cache'], 'MISS')
        other = self.get('/dashboard', self.token[B], datetime_init='2030-06-01', datetime_end='2030-06-30', include='kpis')
        self.assertEqual(other.headers['X-Stats-Cache'], 'MISS')
        self.assertEqual(other.json['kpis']['total'], 1)  # y no el 3 del local A

    def test_a_new_etl_version_invalidates_the_entry(self):
        self.dash()
        self.book(A, datetime.date(2030, 6, 14), DONE, name='Nuevo')
        run_etl(self.dw, now=NOW + datetime.timedelta(minutes=10))
        with self.dw.begin() as conn:  # los dos ETL caen en el mismo segundo real: se adelanta la marca como en una ejecución posterior
            conn.execute(etl_state.update().values(datetime_updated=datetime.datetime.utcnow() + datetime.timedelta(minutes=5)))
        r = self.dash()
        self.assertEqual(r.headers['X-Stats-Cache'], 'MISS')
        self.assertEqual(r.json['kpis']['total'], 4)

    def test_the_lock_is_released_even_if_the_calculation_fails(self):
        with mock.patch.object(Stats, 'build_dashboard', side_effect=OperationalError('x', {}, Exception('y'))):
            self.assertEqual(self.dash().status_code, 503)
        self.assertEqual([k for k in self.redis.data if k.endswith(':lock')], [])
        self.assertEqual(self.dash().status_code, 200)

    def test_single_flight_a_duplicate_waits_for_the_one_calculating(self):
        self.dash()
        key = next(k for k in self.redis.data if not k.endswith(':lock'))
        value = self.redis.data.pop(key)
        self.redis.data[key + ':lock'] = '1'  # otra petición está calculando esta misma consulta
        calls = {'n': 0}
        original = self.redis.get

        def get(k):
            calls['n'] += 1
            if calls['n'] == 3:  # el que calcula termina mientras el duplicado espera
                self.redis.data[key] = value
            return original(k)

        with mock.patch.object(self.redis, 'get', side_effect=get), mock.patch.object(Stats, 'build_dashboard') as build:
            r = self.dash()
        self.assertEqual((r.status_code, r.headers['X-Stats-Cache']), (200, 'HIT'))
        build.assert_not_called()  # no calculó por su cuenta

    def test_a_duplicate_that_waits_too_long_calculates_by_itself(self):
        self.dash()
        key = next(k for k in self.redis.data if not k.endswith(':lock'))
        self.redis.data.pop(key)
        self.redis.data[key + ':lock'] = '1'
        with mock.patch.object(g, 'STATS_LOCK_WAIT_S', 0.2):
            r = self.dash()
        self.assertEqual((r.status_code, r.headers['X-Stats-Cache']), (200, 'MISS'))

    def test_two_requests_with_the_metrics_in_another_order_each_get_their_own_column_order(self):
        body = {'datetime_init': '2030-06-01', 'datetime_end': '2030-06-30', 'group_by': ['month']}
        a = self.post('/query', self.token[A], {**body, 'metrics': ['bookings', 'revenue']})
        b = self.post('/query', self.token[A], {**body, 'metrics': ['revenue', 'bookings']})
        self.assertEqual((a.json['columns'], a.json['rows']), (['month', 'bookings', 'revenue'], [['2030-06', 2, 30.0]]))
        self.assertEqual((b.json['columns'], b.json['rows']), (['month', 'revenue', 'bookings'], [['2030-06', 30.0, 2]]))

    def test_the_effective_limit_is_part_of_the_key_so_equivalent_limits_share_one_entry(self):
        body = {'datetime_init': '2030-06-01', 'datetime_end': '2030-06-30', 'metrics': ['bookings']}
        with mock.patch.object(g, 'STATS_QUERY_MAX_ROWS', 10):
            for limit in (50, 500, 9999):
                self.post('/query', self.token[A], {**body, 'limit': limit})
        self.assertEqual(len([k for k in self.redis.data if not k.endswith(':lock')]), 1)

    def test_a_response_over_the_size_limit_is_returned_but_not_cached(self):
        with mock.patch.object(g, 'STATS_CACHE_MAX_BYTES', 50):
            r = self.dash()
        self.assertEqual((r.status_code, r.headers['X-Stats-Cache']), (200, 'MISS'))
        self.assertEqual(self.redis.data, {})

    def test_a_failure_while_storing_does_not_repeat_the_calculation(self):
        with mock.patch.object(self.redis, 'setex', side_effect=redis.ResponseError('OOM command not allowed')),                 mock.patch.object(Stats, 'build_dashboard', wraps=Stats.build_dashboard) as build:
            r = self.dash()
        self.assertEqual((r.status_code, build.call_count), (200, 1))

    def test_a_duplicate_stops_waiting_when_the_calculation_ended_without_caching(self):
        self.dash()
        key = next(k for k in self.redis.data if not k.endswith(':lock'))
        self.redis.data.pop(key)  # el lock ya no existe y tampoco hay resultado
        started = datetime.datetime.now()
        with mock.patch.object(g, 'STATS_LOCK_WAIT_S', 5):
            self.redis.data[key + ':lock'] = '1'
            original = self.redis.exists
            calls = {'n': 0}

            def exists(k):
                calls['n'] += 1
                self.redis.data.pop(key + ':lock', None)  # termina el que calculaba
                return original(k)

            with mock.patch.object(self.redis, 'exists', side_effect=exists):
                r = self.dash()
        self.assertEqual(r.status_code, 200)
        self.assertLess((datetime.datetime.now() - started).total_seconds(), 3)

    def test_redis_down_does_not_break_the_statistics(self):
        self.redis.fail = True
        r = self.dash()
        self.assertEqual((r.status_code, r.headers['X-Stats-Cache']), (200, 'BYPASS'))

    def test_ttl_zero_disables_the_cache(self):
        with mock.patch.object(g, 'STATS_CACHE_TTL_S', 0):
            self.assertEqual(self.dash().headers['X-Stats-Cache'], 'BYPASS')
        self.assertEqual(self.redis.data, {})


class TestLogging(StatsApiCase):

    def test_one_stats_served_line_per_request_without_personal_data(self):
        with capture_logs() as logs:
            self.get('/dashboard', self.token[A], datetime_init='2030-06-01', datetime_end='2030-06-30', include='kpis,top_clients')
            entries = logs.entries(event='stats.served')
            raw = logs.raw()
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]['data']['kind'], entries[0]['data']['cache'], entries[0]['data']['sections']), ('dashboard', 'BYPASS', ['kpis', 'top_clients']))
        self.assertEqual(entries[0]['local_id'], A)
        for secret in ('Cliente Secreto', '600111222', 'secreto@example.com'):
            self.assertNotIn(secret, raw)

    def test_the_response_exposes_the_cache_header_to_browsers(self):
        r = self.client.options(f'{URL}/dashboard', headers={'Origin': 'https://backend.sublimebarberia.com', 'Access-Control-Request-Method': 'GET'})
        self.assertIn('X-Stats-Cache', (r.headers.get('Access-Control-Expose-Headers') or '') + (self.get('/dashboard', self.token[A]).headers.get('Access-Control-Expose-Headers') or ''))
