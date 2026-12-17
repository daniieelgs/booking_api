"""Telemetría (#225) en la API: la línea `http.request` lleva el tiempo y el número de consultas a la BD de la petición (y nada más que contadores), las tareas de
telemetría no cuelan texto de la consulta, y la telemetría **no** sale por `/stats` ni por ninguna ruta de la API."""
import json
import re
from pathlib import Path

from flask_testing import TestCase
from sqlalchemy import text

from app import create_app, db
from helpers import RequestMetrics
from tests.config_test import config_test
from tests.unit.log_support import capture_logs

ROOT = Path(__file__).resolve().parents[2]


class TestRequestMetrics(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.addCleanup(self.cleanup_db)
        config_test.config(db=db)

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()

    def request_line(self, path, logs):
        lines = [e for e in logs.entries(event='http.request') if e['route'] == path]
        self.assertEqual(len(lines), 1, lines)
        return lines[0]

    def test_a_request_that_queries_the_database_logs_time_and_count(self):
        with capture_logs() as logs:
            self.assertEqual(self.client.get('/health').status_code, 200)
            line = self.request_line('/health', logs)
        self.assertGreaterEqual(line['data']['db_queries'], 1)
        self.assertGreaterEqual(line['data']['db_ms'], 0)
        self.assertLess(line['data']['db_ms'], line['duration_ms'] + 5)  # la BD es parte de la petición, no más

    def test_a_request_without_queries_logs_no_database_fields(self):
        with capture_logs() as logs:
            self.assertEqual(self.client.get('/version').status_code, 200)
            line = self.request_line('/version', logs)
        self.assertNotIn('db_queries', line['data'])
        self.assertNotIn('db_ms', line['data'])

    def test_queries_outside_a_request_accumulate_nothing(self):
        with self.app.app_context():
            db.session.execute(text('SELECT 1'))
            self.assertEqual(RequestMetrics.snapshot(), {})

    def test_the_counters_do_not_leak_between_requests(self):
        with capture_logs() as logs:
            self.client.get('/health')
            self.client.get('/version')
            lines = {e['route']: e for e in logs.entries(event='http.request')}
        self.assertGreaterEqual(lines['/health']['data']['db_queries'], 1)
        self.assertNotIn('db_queries', lines['/version']['data'])

    def test_neither_the_sql_text_nor_its_parameters_reach_the_logs(self):
        with capture_logs() as logs:
            self.client.get('/health')
            raw = logs.raw()
        self.assertNotIn('SELECT 1', raw)

    def test_the_route_is_the_template_never_the_real_url(self):
        with capture_logs() as logs:
            self.client.get('/api/v1/booking/local/' + 'f' * 32 + '/unknown-secret-path-600111222')
            lines = logs.entries(event='http.request')
            raw = logs.raw()
        self.assertNotIn('600111222', raw)
        self.assertTrue(all(e['route'] == 'unmatched' or e['route'].startswith('/') for e in lines))


class TestTelemetryIsNotPartOfTheLocalsApi(TestCase):

    def create_app(self):
        return create_app(config_test)

    def test_no_route_exposes_telemetry(self):
        rules = [rule.rule for rule in self.app.url_map.iter_rules()]
        self.assertEqual([r for r in rules if re.search(r'telemetr|/metrics|tel_', r)], [])

    def test_the_openapi_document_does_not_mention_it(self):
        spec = json.dumps(self.client.get('/openapi.json').json) if self.client.get('/openapi.json').status_code == 200 else ''
        self.assertNotIn('telemetr', spec.lower())
        self.assertNotIn('tel_http_hour', spec)

    def test_the_stats_code_never_reads_the_telemetry_tables(self):
        for name in ('helpers/Stats.py', 'helpers/StatsCache.py', 'resources/stats.py'):
            source = (ROOT / name).read_text(encoding='utf-8')
            for forbidden in ('TelemetrySchema', 'tel_http_hour', 'tel_queue_hour', 'tel_task_hour', 'tel_health_hour', 'tel_booking_hour', 'Telemetry'):
                self.assertNotIn(forbidden, source, f'{name} menciona {forbidden}: la telemetría no entra en /stats')

    def test_the_warehouse_tables_of_the_locals_do_not_include_telemetry(self):
        from helpers.WarehouseSchema import warehouse_metadata
        self.assertEqual([t for t in warehouse_metadata.tables if t.startswith('tel_')], [])


class TestEndToEnd(TestCase):
    """Lo que escribe el logger de verdad (no líneas hechas a mano) es lo que lee la agregación: la forma de las líneas no puede divergir."""

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool
        from helpers.TelemetrySchema import telemetry_metadata
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.addCleanup(self.cleanup_db)
        config_test.config(db=db)
        self.dw = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        telemetry_metadata.create_all(self.dw)
        self.addCleanup(self.dw.dispose)

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()

    def test_real_log_lines_are_aggregated(self):
        from helpers import Telemetry
        from helpers.TelemetrySchema import tel_booking_hour, tel_http_hour, tel_task_hour
        from sqlalchemy import select
        from globals import log
        with capture_logs() as logs:
            self.client.get('/health')
            self.client.get('/version')
            log('Booking created.', event='booking.created', booking_id=1, local_id='a' * 32, source='public')
            log('Task finished', event='task.finished', task='celery_app.tasks.send_email', state='SUCCESS', duration_ms=42.5)
            log('Task failed', level='ERROR', event='task.failed', task='celery_app.tasks.send_email')
            logs.entries()  # espera a que se vacíe la cola
            stats = Telemetry.run_aggregation(self.dw, logs.directory, 'localhost', known_locals={'a' * 32})
            self.assertEqual(stats.skipped, 0)
            with self.dw.connect() as conn:
                http = {r['route']: r for r in conn.execute(select(tel_http_hour)).mappings()}
                booking = list(conn.execute(select(tel_booking_hour)).mappings())
                task = list(conn.execute(select(tel_task_hour)).mappings())
        self.assertEqual(set(http), {'/health', '/version'})
        self.assertGreaterEqual(http['/health']['db_queries'], 1)
        self.assertEqual(http['/version']['db_queries'], 0)
        self.assertEqual((http['/health']['requests'], http['/health']['status_2xx'], http['/health']['method'], http['/health']['local_id']), (1, 1, 'GET', '-'))
        self.assertEqual(sum(http['/health'][c] for c in ('lat_le_5', 'lat_le_10', 'lat_le_25', 'lat_le_50', 'lat_le_100', 'lat_le_250', 'lat_le_500',
                                                          'lat_le_1000', 'lat_le_2500', 'lat_le_5000', 'lat_inf')), 1)
        self.assertEqual((booking[0]['created'], booking[0]['local_id']), (1, 'a' * 32))
        self.assertEqual((task[0]['task'], task[0]['runs'], task[0]['failures'], task[0]['duration_ms_max']), ('celery_app.tasks.send_email', 1, 1, 42.5))


class TestLocalOfAuthenticatedRequests(TestCase):
    """La carga por local solo vale si las peticiones del backoffice (JWT con el id del local, hexadecimal) dicen de qué local son."""

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.addCleanup(self.cleanup_db)
        config_test.config(db=db)

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()

    def test_an_authenticated_request_logs_the_local_of_its_token(self):
        from helpers.security import generateTokens
        from models.local import LocalModel
        local_id = 'ab12' * 8  # el id de un local es un uuid hexadecimal de 32 caracteres
        db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email='l@example.com', location='Europe/Madrid', password='x'))
        db.session.commit()
        with capture_logs() as logs:
            self.client.get('/api/v1/booking/all', headers={'Authorization': f'Bearer {generateTokens(local_id, local_id)}'})
            line = [e for e in logs.entries(event='http.request') if e['route'].endswith('/booking/all')][0]
        self.assertEqual(line.get('local_id'), local_id)

    def test_a_token_identity_that_is_not_an_id_is_not_taken_as_a_local(self):
        from helpers.RequestLogging import _ID_SHAPE
        for value in ('Pepe Garcia', 'a@b.c', '', 'x' * 33, 'a-b', '3310', '12345', 'ab12' * 8 + '\n', 'zz' * 16):  # 3310: el token de usuario lleva el id de la reserva
            self.assertIsNone(_ID_SHAPE.fullmatch(value), value)
        self.assertIsNotNone(_ID_SHAPE.fullmatch('ab12' * 8))
