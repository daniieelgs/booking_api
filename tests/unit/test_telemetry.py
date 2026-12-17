"""Telemetría técnica (#225): esquema y migraciones, acumulador de líneas de log, agregación incremental exactamente-una-vez, reprocesado, muestreo de
colas y de salud, calendario de beat y tareas, y que nada personal llega a las tablas. Almacén en SQLite en memoria y logs en un directorio temporal."""
import datetime
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import StaticPool

from celery_app import tasks
from helpers import Telemetry
from helpers.Telemetry import Accumulator, latency_column, read_new_lines, run_aggregation
from helpers.TelemetrySchema import (LATENCY_BUCKETS_MS, LATENCY_COLUMNS, NO_LOCAL, forbidden_columns, tel_booking_hour, tel_health_hour,
                                     tel_http_hour, tel_log_offset, tel_queue_hour, tel_task_hour, telemetry_metadata)
from scripts.telemetry_schema_sql import render

ROOT = Path(__file__).resolve().parents[2]
A, B = 'a' * 32, 'b' * 32
SERVER = 'primary'
TS = '2030-06-15T10:20:30.123Z'
HOUR = datetime.datetime(2030, 6, 15, 10)


def http(status=200, ms=12.0, route='/api/v1/booking/<int:booking_id>', method='GET', local=A, db_ms=3.0, db_q=2, size=100, ts=TS):
    return json.dumps({'ts': ts, 'level': 'INFO', 'event': 'http.request', 'msg': f'{method} {route} -> {status}', 'uuid': 'u1', 'service': 'api',
                       'server_name': SERVER, 'method': method, 'route': route, 'status': status, 'duration_ms': ms, 'local_id': local,
                       'ip': '203.0.113.7', 'data': {'auth': 'present', 'response_bytes': size, 'db_ms': db_ms, 'db_queries': db_q}})


def event(name, ts=TS, **fields):
    top = {k: fields.pop(k) for k in ('local_id', 'duration_ms') if k in fields}
    return json.dumps({'ts': ts, 'level': 'INFO', 'event': name, 'msg': 'x', 'server_name': SERVER, **top, 'data': fields})


def new_engine():
    engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
    telemetry_metadata.create_all(engine)
    return engine


class TelemetryCase(unittest.TestCase):

    def setUp(self):
        self.engine = new_engine()
        self.dir = tempfile.mkdtemp(prefix='telemetry-test-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(self.engine.dispose)

    def write(self, name, lines, mode='a'):
        with open(Path(self.dir) / name, mode, encoding='utf-8', newline='\n') as f:
            f.write(''.join(line + '\n' for line in lines))

    def run_agg(self, **kw):
        kw.setdefault('known_locals', {A, B})
        return run_aggregation(self.engine, self.dir, SERVER, **kw)

    def rows(self, table):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(table)).mappings().all()]

    def one(self, table):
        rows = self.rows(table)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]


class TestSchema(unittest.TestCase):

    def test_no_column_can_hold_personal_data_or_secrets(self):
        self.assertEqual(forbidden_columns(), [])

    def test_the_guard_does_catch_a_bad_column(self):
        from sqlalchemy import Column, MetaData, String, Table
        bad = MetaData()
        for name in ('client_email', 'ip', 'ip_address', 'phone', 'token', 'request_uuid', 'user_agent'):
            Table(f't_{name}', bad, Column(name, String(5)))
        self.assertEqual(len(forbidden_columns(bad)), 7)

    def test_the_versioned_sql_matches_the_schema(self):
        committed = (ROOT / 'docs/migrations/telemetry-M1-schema.sql').read_text(encoding='utf-8').replace('\r\n', '\n')
        self.assertEqual(committed, render(), 'regenera con: python scripts/telemetry_schema_sql.py --write')

    def test_the_migrations_are_idempotent_and_additive(self):
        for name in ('telemetry-M1-schema.sql', 'telemetry-M2-views.sql'):
            sql = (ROOT / 'docs/migrations' / name).read_text(encoding='utf-8')
            for statement in re.findall(r'^(CREATE (?:OR REPLACE VIEW|TABLE|INDEX)[^\n]*)', sql, re.M):
                self.assertTrue('IF NOT EXISTS' in statement or 'OR REPLACE' in statement, statement)
            self.assertNotRegex(sql, r'(?im)^\s*(ALTER|TRUNCATE|DELETE|UPDATE|INSERT)\b')

    def test_the_latency_columns_follow_the_bucket_bounds(self):
        self.assertEqual(LATENCY_COLUMNS, tuple(f'lat_le_{ms}' for ms in LATENCY_BUCKETS_MS) + ('lat_inf',))
        self.assertEqual(sorted(LATENCY_BUCKETS_MS), list(LATENCY_BUCKETS_MS))
        self.assertTrue(set(LATENCY_COLUMNS) <= {c.name for c in tel_http_hour.columns})

    def test_every_table_has_a_primary_key_starting_with_time_or_server(self):
        for table in telemetry_metadata.tables.values():
            self.assertEqual(table.primary_key.columns.keys()[0], 'server' if table.name == 'tel_log_offset' else 'hour', table.name)

    def test_the_views_run_and_answer_with_the_expected_columns(self):
        """Se ejecutan las vistas del SQL versionado sobre SQLite con `WEEKDAY` y `HOUR` de MariaDB emuladas."""
        engine = new_engine()
        raw = engine.raw_connection()
        raw.driver_connection.create_function('WEEKDAY', 1, lambda v: datetime.datetime.fromisoformat(v).weekday())
        raw.driver_connection.create_function('HOUR', 1, lambda v: datetime.datetime.fromisoformat(v).hour)
        raw.close()
        with engine.begin() as conn:
            conn.execute(tel_http_hour.insert(), [dict(hour=HOUR, server=SERVER, local_id=A, route='/r', method='GET', requests=10, status_2xx=9, status_3xx=0,
                                                       status_4xx=0, status_5xx=1, duration_ms_sum=500.0, db_ms_sum=100.0, db_queries=30, response_bytes=999,
                                                       lat_le_5=2, lat_le_10=3, lat_le_25=5, lat_le_50=0, lat_le_100=0, lat_le_250=0, lat_le_500=0,
                                                       lat_le_1000=0, lat_le_2500=0, lat_le_5000=0, lat_inf=0)])
            conn.execute(tel_queue_hour.insert(), [dict(hour=HOUR, server=SERVER, queue='default', samples=4, depth_sum=8, depth_max=5)])
            conn.execute(tel_health_hour.insert(), [dict(hour=HOUR, server=SERVER, samples=4, ok=3, degraded=1, error=0, critical=0)])
            sql = (ROOT / 'docs/migrations/telemetry-M2-views.sql').read_text(encoding='utf-8')
            sql = re.sub(r'(?m)^--.*$', '', sql).replace('USE booking_dw;', '').replace('CREATE OR REPLACE VIEW', 'CREATE VIEW')
            for statement in [s.strip() for s in sql.split(';') if s.strip()]:
                conn.execute(text(statement))

            def view(name):
                return dict(conn.execute(text(f'SELECT * FROM {name}')).mappings().first())

            load, activity = view('v_tel_load_local_day'), view('v_tel_activity_week_hour')
            endpoint, latency = view('v_tel_endpoint_day'), view('v_tel_latency_hour')
            queue, health = view('v_tel_queue_hour'), view('v_tel_health_hour')
        self.assertEqual((load['day'], load['requests'], load['errors_5xx'], load['db_queries']), ('2030-06-15', 10, 1, 30))
        self.assertEqual((activity['weekday'], activity['hour_of_day'], activity['requests']), (5, 10, 10))  # sábado
        self.assertEqual((endpoint['avg_ms'], endpoint['avg_db_queries']), (50.0, 3.0))
        self.assertEqual((latency['le_5'], latency['le_10'], latency['le_25'], latency['le_5000']), (2, 5, 10, 10))
        self.assertEqual((queue['depth_avg'], queue['depth_max']), (2.0, 5))
        self.assertEqual(health['ok_ratio'], 0.75)


class TestAccumulator(unittest.TestCase):

    def acc(self, *lines, locals_=(A, B)):
        a = Accumulator(SERVER, set(locals_))
        for line in lines:
            a.add(json.loads(line))
        return a

    def test_a_request_is_counted_by_hour_server_local_route_and_method(self):
        a = self.acc(http(200, 12), http(404, 30), http(500, 7000, db_ms=1, db_q=1, size=50))
        (row,) = a.http.values()
        self.assertEqual((row['hour'], row['server'], row['local_id'], row['route'], row['method']),
                         (HOUR, SERVER, A, '/api/v1/booking/<int:booking_id>', 'GET'))
        self.assertEqual((row['requests'], row['status_2xx'], row['status_4xx'], row['status_5xx']), (3, 1, 1, 1))
        self.assertEqual((row['duration_ms_sum'], row['db_ms_sum'], row['db_queries'], row['response_bytes']), (7042.0, 7.0, 5, 250))

    def test_each_duration_lands_in_the_first_bucket_that_holds_it(self):
        self.assertEqual([latency_column(ms) for ms in (0, 5, 5.1, 25, 99.9, 100, 5000, 5000.1, 99999)],
                         ['lat_le_5', 'lat_le_5', 'lat_le_10', 'lat_le_25', 'lat_le_100', 'lat_le_100', 'lat_le_5000', 'lat_inf', 'lat_inf'])
        (row,) = self.acc(http(ms=4), http(ms=4), http(ms=60), http(ms=9000)).http.values()
        self.assertEqual({c: row[c] for c in LATENCY_COLUMNS if row[c]}, {'lat_le_5': 2, 'lat_le_100': 1, 'lat_inf': 1})
        self.assertEqual(sum(row[c] for c in LATENCY_COLUMNS), row['requests'])

    def test_labels_must_match_the_whole_value_not_just_up_to_a_trailing_newline(self):
        a = self.acc(http(local=A + '\n', route='/api/v1/ok'), http(route='/api/v1/x\n'), event('task.finished', task='celery_app.tasks.x\n', duration_ms=1.0),
                     locals_=(A, A + '\n'))
        by_route = {r['route']: r['local_id'] for r in a.http.values()}
        self.assertEqual(by_route['/api/v1/ok'], NO_LOCAL)  # a…a+salto de línea no es un id, aunque esté en el conjunto de locales
        self.assertNotIn('/api/v1/x\n', by_route)
        self.assertIn('unmatched', by_route)
        self.assertEqual(a.task, {})

    def test_numbers_that_are_not_real_measurements_are_ignored(self):
        a = Accumulator(SERVER, {A})
        a.add({'ts': TS, 'event': 'http.request', 'method': 'GET', 'route': '/x', 'status': 200, 'duration_ms': 10 ** 30, 'local_id': A,
               'data': {'db_ms': -5, 'db_queries': 10 ** 40, 'response_bytes': True}})
        (row,) = a.http.values()
        self.assertEqual((row['duration_ms_sum'], row['db_ms_sum'], row['db_queries'], row['response_bytes'], row['lat_inf']), (0, 0, 0, 0, 0))

    def test_different_labels_make_different_rows(self):
        a = self.acc(http(local=A), http(local=B), http(method='POST'), http(route='/api/v1/other'), http(ts='2030-06-15T11:00:00.000Z'))
        self.assertEqual(len(a.http), 5)

    def test_a_local_that_does_not_exist_or_is_not_an_id_is_counted_as_no_local(self):
        """El `local_id` de una petición pública sale del texto de la URL: no puede crear etiquetas (ni colar texto) en las tablas."""
        a = self.acc(http(local='x' * 32), http(local='Pepe Garcia 600111222'), http(local="a'; DROP TABLE x"), http(local=None), http(local='z' * 80),
                     http(local=7))
        self.assertEqual({r['local_id'] for r in a.http.values()}, {NO_LOCAL})
        self.assertEqual(sum(r['requests'] for r in a.http.values()), 6)

    def test_without_a_known_set_any_id_shaped_value_is_accepted(self):
        a = Accumulator(SERVER, None)
        a.add(json.loads(http(local='c' * 32)))
        self.assertEqual({r['local_id'] for r in a.http.values()}, {'c' * 32})

    def test_unknown_methods_and_odd_routes_are_normalized(self):
        a = self.acc(http(method='FOOBAR'), http(route='/api/v1/' + 'x' * 300), http(route='no slash, "quoted" text 600111222'), http(route=None))
        self.assertEqual({r['method'] for r in a.http.values()}, {'GET', 'OTHER'})
        self.assertEqual(max(len(r['route']) for r in a.http.values()), 120)
        self.assertIn('unmatched', {r['route'] for r in a.http.values()})
        self.assertNotIn('no slash, "quoted" text 600111222', {r['route'] for r in a.http.values()})

    def test_lines_with_the_wrong_shape_are_skipped_not_fatal(self):
        a = Accumulator(SERVER, {A})
        for bad in ({'event': 'http.request', 'ts': 'nope', 'status': 200}, {'event': 'http.request', 'ts': TS, 'status': 'ok'},
                    {'event': 'http.request', 'ts': TS, 'status': 99}, {'event': 'http.request', 'status': 200}, [], 'text', 7):
            a.add(bad)
        self.assertEqual((a.counted, a.skipped, len(a.http)), (0, 7, 0))

    def test_other_events_are_neither_counted_nor_errors(self):
        a = self.acc(event('booking.cancelled'), event('email.sent'), event('warehouse.done'))
        self.assertEqual((a.counted, a.skipped), (0, 0))

    def test_booking_events(self):
        a = self.acc(event('booking.created', local_id=A, source='public'), event('booking.created', local_id=A),
                     event('booking.lock_waited', local_id=A, waited_ms=250, retries=2), event('booking.lock_timeout', local_id=A),
                     event('booking.slot_conflict', local_id=A, layer='database'), event('booking.created', local_id=B))
        rows = {r['local_id']: r for r in a.booking.values()}
        self.assertEqual((rows[A]['created'], rows[A]['lock_waited'], rows[A]['lock_wait_ms_sum'], rows[A]['lock_timeouts'], rows[A]['slot_conflicts']),
                         (2, 1, 250.0, 1, 1))
        self.assertEqual(rows[B]['created'], 1)

    def test_task_events(self):
        a = self.acc(event('task.finished', task='celery_app.tasks.send_email', duration_ms=120.0, state='SUCCESS'),
                     event('task.finished', task='celery_app.tasks.send_email', duration_ms=300.0, state='SUCCESS'),
                     event('task.failed', task='celery_app.tasks.send_email'), event('task.retry', task='celery_app.tasks.send_email'),
                     event('task.finished', task='bad name; drop', duration_ms=1.0))
        (row,) = a.task.values()
        self.assertEqual((row['runs'], row['failures'], row['retries'], row['duration_ms_sum'], row['duration_ms_max']), (2, 1, 1, 420.0, 300.0))
        self.assertEqual(a.skipped, 1)

    def test_personal_data_in_a_line_never_reaches_a_row(self):
        marker = ['203.0.113.7', 'maria.lopez@example.com', '600111222', 'Maria Lopez', 'Bearer abc.def.ghi', 'uuid-secret-1234']
        dirty = json.dumps({'ts': TS, 'event': 'http.request', 'method': 'GET', 'route': '/api/v1/x', 'status': 200, 'duration_ms': 5,
                            'local_id': A, 'ip': marker[0], 'uuid': marker[5], 'msg': ' '.join(marker[1:4]),
                            'data': {'client_email': marker[1], 'client_tlf': marker[2], 'name': marker[3], 'authorization': marker[4]},
                            'error': {'message': marker[1], 'stack': marker[3]}})
        a = self.acc(http(), dirty, event('booking.created', local_id=A, client_email=marker[1], client_name=marker[3]))
        dumped = json.dumps([list(r.values()) for _table, rows in a.tables() for r in rows], default=str)
        for secret in marker:
            self.assertNotIn(secret, dumped)


class TestReadingFiles(TelemetryCase):

    def test_only_complete_lines_are_read_and_the_partial_one_waits(self):
        path = Path(self.dir) / 'app-2030-06-15.jsonl'
        path.write_bytes(b'{"a":1}\n{"b":2}\n{"c":')
        lines, offset = read_new_lines(str(path), 0, 1000)
        self.assertEqual((lines, offset), ([b'{"a":1}', b'{"b":2}'], 16))
        path.write_bytes(path.read_bytes() + b'3}\n')
        self.assertEqual(read_new_lines(str(path), offset, 1000), ([b'{"c":3}'], 24))
        self.assertEqual(read_new_lines(str(path), 24, 1000), ([], 24))

    def test_a_single_line_longer_than_the_budget_is_skipped_not_stuck(self):
        path = Path(self.dir) / 'app-2030-06-15.jsonl'
        path.write_bytes(b'x' * 50)
        self.assertEqual(read_new_lines(str(path), 0, 50), ([], 50))
        self.assertEqual(read_new_lines(str(path), 0, 100), ([], 0))  # una línea a medias más corta que el tope espera


class TestAggregation(TelemetryCase):

    def test_it_aggregates_every_source_but_not_the_error_file(self):
        self.write('app-2030-06-15.jsonl', [http(), http(500)])
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=5.0)])
        self.write('reminders-2030-06-15.jsonl', [event('task.finished', task='t.b', duration_ms=7.0)])
        self.write('error-2030-06-15.jsonl', [http(500), http(500), http(500)])  # repite lo de los demás
        stats = self.run_agg()
        self.assertEqual((stats.files, stats.counted, stats.skipped), (3, 4, 0))
        self.assertEqual(self.one(tel_http_hour)['requests'], 2)
        self.assertEqual({r['task'] for r in self.rows(tel_task_hour)}, {'t.a', 't.b'})

    def test_each_run_adds_only_what_is_new(self):
        self.write('app-2030-06-15.jsonl', [http(), http()])
        self.run_agg()
        self.assertEqual(self.run_agg().counted, 0)
        self.write('app-2030-06-15.jsonl', [http()])
        self.run_agg()
        self.assertEqual(self.one(tel_http_hour)['requests'], 3)

    def test_running_it_twice_never_duplicates(self):
        self.write('app-2030-06-15.jsonl', [http() for _ in range(5)])
        for _ in range(3):
            self.run_agg()
        self.assertEqual(self.one(tel_http_hour)['requests'], 5)

    def test_a_failure_in_the_middle_leaves_nothing_half_done_and_the_next_run_completes(self):
        self.write('app-2030-06-14.jsonl', [http(ts='2030-06-14T09:00:00.000Z')] * 2)
        self.write('app-2030-06-15.jsonl', [http()] * 3)
        real, calls = Telemetry.upsert_add, {'n': 0}

        def flaky(conn, table, rows):
            if table.name == 'tel_http_hour':
                calls['n'] += 1
                if calls['n'] > 1:
                    raise RuntimeError('BD caída')
            return real(conn, table, rows)

        with mock.patch.object(Telemetry, 'upsert_add', flaky), self.assertRaises(RuntimeError):
            self.run_agg()
        self.assertEqual(sum(r['requests'] for r in self.rows(tel_http_hour)), 2)  # solo el primer fichero, entero
        offsets = {r['log_file']: r['bytes_read'] for r in self.rows(tel_log_offset)}
        self.assertEqual(offsets.get('app-2030-06-15.jsonl', 0), 0)
        self.run_agg()
        self.assertEqual(sum(r['requests'] for r in self.rows(tel_http_hour)), 5)

    def test_a_partial_last_line_is_counted_once_it_is_complete(self):
        path = Path(self.dir) / 'app-2030-06-15.jsonl'
        full = http()
        path.write_text(full + '\n' + full[:40], encoding='utf-8')
        self.assertEqual(self.run_agg().counted, 1)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(full[40:] + '\n')
        self.assertEqual(self.run_agg().counted, 1)
        self.assertEqual(self.one(tel_http_hour)['requests'], 2)

    def test_poison_lines_are_skipped_and_never_block_the_aggregation(self):
        deep = '[' * 5000 + ']' * 5000
        poison = ['{"event": "http.request", "ts": "%s", "status": 200, "duration_ms": Infinity, "route": "/x", "method": "GET"}' % TS,
                  '{"event": "http.request", "ts": "%s", "status": 200, "duration_ms": NaN}' % TS, deep, '{"event":"http.request","data":' + deep + '}',
                  '{"event": "http.request", "ts": "%s", "status": 200, "route": "/x", "method": "GET", "data": [1, 2]}' % TS]
        self.write('app-2030-06-15.jsonl', poison + [http()])
        stats = self.run_agg()
        self.assertEqual(stats.counted, 2)  # la última «veneno» (data como lista) cuenta como petición sin medidas, y la buena
        self.assertEqual(stats.skipped, 4)
        self.assertEqual(self.run_agg().counted, 0)  # el desplazamiento avanzó: no se atasca

    def test_a_budget_ending_mid_line_does_not_corrupt_the_next_file(self):
        first = [http() for _ in range(8)]
        second = [http(local=B) for _ in range(4)]
        self.write('app-2030-06-14.jsonl', first)
        self.write('app-2030-06-15.jsonl', second)
        size = len(first[0]) + 1
        budget = size * 5 + 30  # acaba a mitad de la sexta línea del primer fichero
        passes = 0
        while self.run_agg(max_bytes=budget).pending and passes < 20:
            passes += 1
        self.run_agg(max_bytes=budget)
        counts = {r['local_id']: r['requests'] for r in self.rows(tel_http_hour)}
        self.assertEqual(counts, {A: 8, B: 4})

    def test_only_the_full_budget_may_skip_an_oversize_line(self):
        path = Path(self.dir) / 'app-2030-06-15.jsonl'
        path.write_bytes(b'x' * 20 + b'\n')
        self.assertEqual(read_new_lines(str(path), 0, 10, skip_oversize=True), ([], 10))
        self.assertEqual(read_new_lines(str(path), 0, 10, skip_oversize=False), ([], 0))

    def test_invalid_json_lines_are_skipped_and_counted(self):
        self.write('app-2030-06-15.jsonl', [http(), 'esto no es json', '{"event": "http.request", ', http()])
        stats = self.run_agg()
        self.assertEqual((stats.counted, stats.skipped), (2, 2))

    def test_the_byte_budget_leaves_the_rest_for_the_next_pass(self):
        lines = [http() for _ in range(40)]
        self.write('app-2030-06-15.jsonl', lines)
        size = len(lines[0]) + 1
        first = self.run_agg(max_bytes=size * 10)
        self.assertTrue(first.pending)
        self.assertEqual(self.one(tel_http_hour)['requests'], 10)
        while self.run_agg(max_bytes=size * 10).pending:
            pass
        self.assertEqual(self.one(tel_http_hour)['requests'], 40)

    def test_a_replaced_or_truncated_file_is_read_again_from_the_start(self):
        self.write('app-2030-06-15.jsonl', [http()] * 4)
        self.run_agg()
        self.write('app-2030-06-15.jsonl', [http()], mode='w')
        self.run_agg()
        self.assertEqual(self.one(tel_http_hour)['requests'], 5)

    def test_dry_run_counts_and_writes_nothing(self):
        self.write('app-2030-06-15.jsonl', [http()] * 3)
        stats = self.run_agg(dry_run=True)
        self.assertEqual((stats.counted, self.rows(tel_http_hour), self.rows(tel_log_offset)), (3, [], []))

    def test_servers_keep_their_own_offsets(self):
        self.write('app-2030-06-15.jsonl', [http()] * 2)
        run_aggregation(self.engine, self.dir, 'secondary', known_locals={A})
        self.run_agg()
        self.assertEqual({r['server'] for r in self.rows(tel_log_offset)}, {'primary', 'secondary'})
        self.assertEqual(self.one(tel_http_hour)['requests'], 4)  # cada uno agrega «sus» logs; aquí comparten directorio a propósito

    def test_offsets_of_long_gone_logs_are_pruned_by_the_date_in_the_name_and_live_ones_stay(self):
        self.write('app-2030-06-15.jsonl', [http()])
        today = datetime.datetime.utcnow().date()
        old, recent = (today - datetime.timedelta(days=400)).isoformat(), (today - datetime.timedelta(days=5)).isoformat()
        now = datetime.datetime.utcnow()  # recién actualizadas: la poda NO mira esta fecha
        with self.engine.begin() as conn:
            conn.execute(tel_log_offset.insert(), [dict(server=SERVER, log_file=f'app-{old}.jsonl', bytes_read=9, datetime_updated=now),
                                                   dict(server=SERVER, log_file=f'app-{recent}.jsonl', bytes_read=9, datetime_updated=now)])
        self.run_agg()
        self.assertEqual({r['log_file'] for r in self.rows(tel_log_offset)}, {'app-2030-06-15.jsonl', f'app-{recent}.jsonl'})

    def test_a_missing_or_empty_log_directory_never_prunes_or_rereads(self):
        self.write('app-2030-06-15.jsonl', [http()] * 3)
        self.run_agg()
        old = (datetime.datetime.utcnow().date() - datetime.timedelta(days=400)).isoformat()
        with self.engine.begin() as conn:
            conn.execute(tel_log_offset.insert(), [dict(server=SERVER, log_file=f'app-{old}.jsonl', bytes_read=9, datetime_updated=datetime.datetime(2020, 1, 1))])
        before = self.rows(tel_log_offset)
        self.assertEqual(run_aggregation(self.engine, self.dir + '-gone', SERVER, known_locals={A}).files, 0)
        empty = tempfile.mkdtemp(prefix='telemetry-empty-')
        self.addCleanup(shutil.rmtree, empty, True)
        self.assertEqual(run_aggregation(self.engine, empty, SERVER, known_locals={A}).files, 0)
        self.assertEqual(self.rows(tel_log_offset), before)
        self.run_agg()  # al volver el directorio no se relee nada
        self.assertEqual(self.one(tel_http_hour)['requests'], 3)

    def test_a_long_server_name_is_normalized_once_everywhere(self):
        long_name = 'servidor-' + 'x' * 60
        self.write('app-2030-06-15.jsonl', [http()])
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=1.0)])
        run_aggregation(self.engine, self.dir, long_name, known_locals={A})
        self.assertEqual({r['server'] for r in self.rows(tel_log_offset)}, {long_name[:40]})
        Telemetry.reprocess(self.engine, self.dir, long_name, datetime.date(2030, 6, 15), today=datetime.date(2030, 6, 15))
        self.assertEqual({r['bytes_read'] for r in self.rows(tel_log_offset)}, {0})  # encontró y reinició los desplazamientos con el nombre normalizado

    def test_other_files_in_the_directory_are_ignored(self):
        for name in ('app-2030-06-15.jsonl.gz', 'app-latest.jsonl', 'notes.txt', 'app-2030-13-45.jsonl', 'api-2030-06-15.jsonl'):
            (Path(self.dir) / name).write_text(http() + '\n', encoding='utf-8')
        self.assertEqual(self.run_agg().files, 0)

    def test_a_missing_directory_is_not_an_error(self):
        self.assertEqual(run_aggregation(self.engine, self.dir + '-nope', SERVER, known_locals=set()).files, 0)


class TestReprocess(TelemetryCase):

    def populate(self):
        self.write('app-2030-06-14.jsonl', [http(ts='2030-06-14T09:00:00.000Z')] * 2)
        self.write('app-2030-06-15.jsonl', [http()] * 3 + [event('booking.created', local_id=A)])
        self.write('celery-2030-06-14.jsonl', [event('task.finished', task='t.a', duration_ms=5.0, ts='2030-06-14T09:00:00.000Z')])
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=5.0)])
        self.run_agg()

    def snapshot(self):
        return [[tuple(sorted(r.items(), key=str)) for r in self.rows(t)] for t in (tel_http_hour, tel_booking_hour, tel_task_hour)]

    def test_reprocessing_gives_the_same_result_and_can_be_repeated(self):
        self.populate()
        before = self.snapshot()
        for _ in range(2):
            Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 14), today=datetime.date(2030, 6, 15))
            self.assertEqual(self.rows(tel_http_hour), [])  # el borrado y el reinicio son una transacción; el recálculo, la agregación normal
            self.run_agg()
            self.assertEqual(self.snapshot(), before)

    def test_it_only_touches_days_from_the_requested_one(self):
        self.populate()
        Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 15), today=datetime.date(2030, 6, 15))
        self.assertEqual([r['hour'].day for r in self.rows(tel_http_hour)], [14])
        self.run_agg()
        self.assertEqual(sum(r['requests'] for r in self.rows(tel_http_hour)), 5)

    def test_it_refuses_when_a_day_has_no_log_because_the_hours_could_not_be_recomputed(self):
        self.populate()
        before = self.snapshot()
        with self.assertRaises(Telemetry.ReprocessError):
            Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 10), today=datetime.date(2030, 6, 15))
        self.assertEqual(self.snapshot(), before)  # no borró nada
        Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 10), today=datetime.date(2030, 6, 15), force=True)
        self.assertEqual(self.rows(tel_http_hour), [])

    def test_it_also_refuses_when_the_celery_log_of_a_day_is_gone(self):
        self.write('app-2030-06-14.jsonl', [http(ts='2030-06-14T09:00:00.000Z')])
        self.write('app-2030-06-15.jsonl', [http()])
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=5.0)])
        self.run_agg()
        with self.assertRaises(Telemetry.ReprocessError) as raised:
            Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 14), today=datetime.date(2030, 6, 15))
        self.assertIn('celery', str(raised.exception))
        self.assertEqual(Telemetry.reprocess_missing(self.dir, datetime.date(2030, 6, 14), datetime.date(2030, 6, 15)), {'celery': ['2030-06-14']})
        self.assertEqual(len(self.rows(tel_http_hour)), 2)  # no borró nada

    def test_it_never_touches_the_sampled_tables_or_other_servers(self):
        self.populate()
        Telemetry.record_queue_depths(self.engine, SERVER, {'default': 3}, now=HOUR)
        Telemetry.record_health(self.engine, SERVER, 'ok', now=HOUR)
        with self.engine.begin() as conn:
            conn.execute(tel_http_hour.insert(), [dict(hour=HOUR, server='secondary', local_id=A, route='/x', method='GET', requests=7, status_2xx=7,
                                                       status_3xx=0, status_4xx=0, status_5xx=0, duration_ms_sum=1.0, db_ms_sum=0.0, db_queries=0,
                                                       response_bytes=0, **{c: 0 for c in LATENCY_COLUMNS})])
        Telemetry.reprocess(self.engine, self.dir, SERVER, datetime.date(2030, 6, 14), today=datetime.date(2030, 6, 15))
        self.assertEqual([r['server'] for r in self.rows(tel_http_hour)], ['secondary'])
        self.assertEqual((len(self.rows(tel_queue_hour)), len(self.rows(tel_health_hour))), (1, 1))


class TestSampling(TelemetryCase):

    def test_queue_samples_add_up_within_the_hour_and_keep_the_maximum(self):
        for depth in (0, 5, 2):
            Telemetry.record_queue_depths(self.engine, SERVER, {'default': depth, 'priority': 0}, now=HOUR + datetime.timedelta(minutes=depth))
        rows = {r['queue']: r for r in self.rows(tel_queue_hour)}
        self.assertEqual((rows['default']['samples'], rows['default']['depth_sum'], rows['default']['depth_max']), (3, 7, 5))
        self.assertEqual((rows['priority']['samples'], rows['priority']['depth_max']), (3, 0))
        Telemetry.record_queue_depths(self.engine, SERVER, {'default': 1}, now=HOUR + datetime.timedelta(hours=1))
        self.assertEqual(len(self.rows(tel_queue_hour)), 3)

    def test_health_samples_count_each_state(self):
        for state in ('ok', 'ok', 'degraded', 'critical'):
            Telemetry.record_health(self.engine, SERVER, state, now=HOUR)
        row = self.one(tel_health_hour)
        self.assertEqual((row['samples'], row['ok'], row['degraded'], row['error'], row['critical']), (4, 2, 1, 0, 1))
        with self.assertRaises(ValueError):
            Telemetry.record_health(self.engine, SERVER, 'fine')

    def test_queue_depths_come_from_the_length_of_each_list(self):
        redis = mock.Mock()
        redis.llen.side_effect = lambda q: {'priority': 2, 'default': None}.get(q, 0)
        self.assertEqual(Telemetry.read_queue_depths(redis, ['priority', 'default', 'reminders']), {'priority': 2, 'default': 0, 'reminders': 0})

    def test_the_scheduled_sample_stores_queues_and_health(self):
        redis = mock.Mock()
        redis.llen.return_value = 4
        with mock.patch.multiple(Telemetry.g, TELEMETRY_ENABLED=True, TELEMETRY_QUEUES='default,warehouse', SERVER_NAME=SERVER), \
                mock.patch('helpers.Database.create_redis_connection', return_value=redis), mock.patch.object(Telemetry, 'current_health', return_value='degraded'):
            result = Telemetry.run_scheduled_sample(engine=self.engine)
        self.assertEqual(result, {'queues': {'default': 4, 'warehouse': 4}, 'health': 'degraded'})
        self.assertEqual({r['queue'] for r in self.rows(tel_queue_hour)}, {'default', 'warehouse'})
        self.assertEqual(self.one(tel_health_hour)['degraded'], 1)

    def test_a_redis_failure_still_records_the_health(self):
        with mock.patch.multiple(Telemetry.g, TELEMETRY_ENABLED=True, SERVER_NAME=SERVER), \
                mock.patch('helpers.Database.create_redis_connection', side_effect=ConnectionError('Redis caído')), \
                mock.patch.object(Telemetry, 'current_health', return_value='error'):
            result = Telemetry.run_scheduled_sample(engine=self.engine)
        self.assertEqual(result, {'health': 'error'})
        self.assertEqual(self.one(tel_health_hour)['error'], 1)


class TestSwitchAndSchedule(unittest.TestCase):

    def test_switched_off_it_schedules_and_does_nothing(self):
        for enabled, uri in ((False, 'sqlite://'), (True, '')):
            with mock.patch.multiple(Telemetry.g, TELEMETRY_ENABLED=enabled, WAREHOUSE_DATABASE_URI=uri):
                self.assertEqual(Telemetry.beat_schedule(), {})
        with mock.patch.object(Telemetry.g, 'TELEMETRY_ENABLED', False):
            self.assertIsNone(Telemetry.run_scheduled_aggregation())
            self.assertIsNone(Telemetry.run_scheduled_sample())
            self.assertIsNone(tasks.telemetry_aggregate())
            self.assertIsNone(tasks.telemetry_sample())

    def test_the_schedule_has_both_tasks_on_the_warehouse_queue_with_floors(self):
        with mock.patch.multiple(Telemetry.g, TELEMETRY_ENABLED=True, WAREHOUSE_DATABASE_URI='sqlite://', TELEMETRY_INTERVAL_S=1, TELEMETRY_SAMPLE_INTERVAL_S=1,
                                 WAREHOUSE_QUEUE='warehouse'):
            schedule = Telemetry.beat_schedule()
        self.assertEqual({k: (v['task'], v['schedule'], v['options']) for k, v in schedule.items()}, {
            'telemetry-aggregate': ('celery_app.tasks.telemetry_aggregate', 60.0, {'queue': 'warehouse'}),
            'telemetry-sample': ('celery_app.tasks.telemetry_sample', 30.0, {'queue': 'warehouse'})})

    def test_the_task_names_and_queues_are_the_ones_scheduled(self):
        self.assertEqual((tasks.telemetry_aggregate.name, tasks.telemetry_aggregate.queue), (Telemetry.AGGREGATE_TASK, 'warehouse'))
        self.assertEqual((tasks.telemetry_sample.name, tasks.telemetry_sample.queue), (Telemetry.SAMPLE_TASK, 'warehouse'))

    def test_the_warehouse_beat_carries_the_etl_and_the_telemetry(self):
        source = (ROOT / 'make_celery_warehouse.py').read_text(encoding='utf-8')
        self.assertIn('beat_schedule(), **Telemetry.beat_schedule()', source)

    def test_the_shared_beat_never_schedules_telemetry(self):
        import app as app_module
        from tests.config_test import config_test
        with mock.patch.multiple('globals', TELEMETRY_ENABLED=True, WAREHOUSE_DATABASE_URI='sqlite://'):
            created = app_module.create_app(config_test)
        names = {e['task'].rsplit('.', 1)[-1] for e in created.config['CELERY']['beat_schedule'].values()}
        self.assertFalse({'telemetry_aggregate', 'telemetry_sample'} & names)

    def test_a_failing_task_raises_so_celery_records_it(self):
        with mock.patch.object(Telemetry, 'run_scheduled_aggregation', side_effect=RuntimeError('x')), self.assertRaises(RuntimeError):
            tasks.telemetry_aggregate()


class TestLockWaitEvent(unittest.TestCase):

    def patched(self, atomic):
        from helpers import BookingController
        return BookingController, mock.patch.multiple(BookingController, is_redis_test_mode=mock.Mock(return_value=False),
                                                      create_redis_connection=mock.Mock(return_value=mock.Mock()), perform_atomic_booking=atomic)

    def test_waiting_for_the_booking_lock_leaves_one_event_with_the_wait(self):
        from tests.unit.log_support import capture_logs
        results = iter([False, False, True])
        controller, patch = self.patched(mock.Mock(side_effect=lambda *a, **k: next(results)))
        with capture_logs() as logs, patch, mock.patch.object(controller.time, 'sleep'):
            controller.waitAndRegisterBooking(A, '2030-06-15 10:00', sleep_time=0)
            waited = logs.entries(event='booking.lock_waited')
        self.assertEqual(len(waited), 1)
        self.assertEqual((waited[0]['local_id'], waited[0]['data']['attempts']), (A, 2))

    def test_no_event_when_the_lock_was_free(self):
        from tests.unit.log_support import capture_logs
        controller, patch = self.patched(mock.Mock(return_value=True))
        with capture_logs() as logs, patch:
            controller.waitAndRegisterBooking(A, '2030-06-15 10:00')
            self.assertEqual(logs.entries(event='booking.lock_waited'), [])


class TestAggregateScript(TelemetryCase):

    def script(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('telemetry_aggregate_script', ROOT / 'scripts' / 'telemetry_aggregate.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def call(self, *argv, confirm=None):
        script = self.script()
        return script.run(script.parse_args(list(argv)), engine=self.engine, log_dir=self.dir, server=SERVER, known_locals={A, B},
                          confirm=confirm or (lambda _prompt: 's'))

    def test_it_repeats_passes_until_nothing_is_pending(self):
        lines = [http() for _ in range(30)]
        self.write('app-2030-06-15.jsonl', lines)
        with mock.patch.object(Telemetry.g, 'TELEMETRY_MAX_BYTES_PER_RUN', (len(lines[0]) + 1) * 10):
            out = self.call()
        self.assertGreaterEqual(out['passes'], 3)
        self.assertEqual((out['counted'], out['pending']), (30, False))
        self.assertEqual(self.one(tel_http_hour)['requests'], 30)

    def test_dry_run_writes_nothing(self):
        self.write('app-2030-06-15.jsonl', [http()] * 4)
        out = self.call('--dry-run')
        self.assertEqual((out['counted'], out['passes'], self.rows(tel_http_hour)), (4, 1, []))

    def test_reprocessing_asks_first_and_a_no_changes_nothing(self):
        self.write('app-2030-06-15.jsonl', [http()] * 2)
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=1.0)])
        self.call()
        out = self.call('--reprocess-from', '2030-06-15', confirm=lambda _prompt: 'n')
        self.assertEqual(out, {'cancelled': True})
        self.assertEqual(self.one(tel_http_hour)['requests'], 2)

    def test_reprocessing_with_yes_recomputes_the_same_totals(self):
        self.write('app-2030-06-15.jsonl', [http()] * 2)
        self.write('celery-2030-06-15.jsonl', [event('task.finished', task='t.a', duration_ms=1.0)])
        self.call()
        out = self.call('--reprocess-from', '2030-06-15', '--yes')
        self.assertEqual(out['reprocess']['files_reset'], 2)
        self.assertEqual(self.one(tel_http_hour)['requests'], 2)

    def test_missing_days_without_force_are_reported_and_nothing_is_asked_or_deleted(self):
        self.write('app-2030-06-15.jsonl', [http()])
        self.call()
        out = self.call('--reprocess-from', '2030-06-01', '--yes', confirm=lambda p: self.fail('no debe preguntar'))
        self.assertIn('faltan logs', out['reprocess'])
        self.assertEqual(self.one(tel_http_hour)['requests'], 1)

    def test_force_with_missing_days_asks_even_with_yes_and_names_what_is_lost(self):
        self.write('app-2030-06-15.jsonl', [http()])
        self.call()
        prompts = []
        out = self.call('--reprocess-from', '2030-06-14', '--force', '--yes', confirm=lambda p: prompts.append(p) or 'n')
        self.assertEqual(out, {'cancelled': True})
        self.assertEqual(len(prompts), 1)
        self.assertIn('SE PERDERÁN', prompts[0])
        self.assertEqual(self.one(tel_http_hour)['requests'], 1)


class TestRetentionPurge(TelemetryCase):
    """Paso `telemetry` de la purga (#225): 3 años, por tramos de un día, con suelo de 90 días y sin tocar lo reciente."""
    NOW = datetime.datetime(2030, 6, 15, 12, 30)

    def seed(self, days_old):
        hour = self.NOW.replace(minute=0) - datetime.timedelta(days=days_old)
        with self.engine.begin() as conn:
            conn.execute(tel_http_hour.insert(), [dict(hour=hour, server=SERVER, local_id=A, route='/x', method='GET', requests=1, status_2xx=1, status_3xx=0,
                                                       status_4xx=0, status_5xx=0, duration_ms_sum=1.0, db_ms_sum=0.0, db_queries=0, response_bytes=0,
                                                       **{c: 0 for c in LATENCY_COLUMNS})])
            conn.execute(tel_booking_hour.insert(), [dict(hour=hour, server=SERVER, local_id=A, created=1, lock_waited=0, lock_wait_ms_sum=0.0, lock_timeouts=0,
                                                          slot_conflicts=0)])
            conn.execute(tel_task_hour.insert(), [dict(hour=hour, server=SERVER, task='t', runs=1, failures=0, retries=0, duration_ms_sum=1.0, duration_ms_max=1.0)])
            conn.execute(tel_queue_hour.insert(), [dict(hour=hour, server=SERVER, queue='default', samples=1, depth_sum=0, depth_max=0)])
            conn.execute(tel_health_hour.insert(), [dict(hour=hour, server=SERVER, samples=1, ok=1, degraded=0, error=0, critical=0)])

    def purge(self, dry_run=False, retention=1095, budget=None):
        from helpers import Purge
        with mock.patch('helpers.WarehouseEtl.warehouse_engine', return_value=self.engine), mock.patch.object(Purge.g, 'TELEMETRY_RETENTION_DAYS', retention), \
                mock.patch.object(Purge.g, 'PURGE_PAUSE_MS', 0):
            return Purge.purge_telemetry(self.NOW, dry_run, budget)

    def counts(self):
        from helpers.TelemetrySchema import TIME_SERIES
        return {t.name: len(self.rows(t)) for t in TIME_SERIES}

    def test_it_deletes_older_than_three_years_in_every_series_and_keeps_the_rest(self):
        for days in (1200, 1100, 1096, 1000, 100, 0):
            self.seed(days)
        result = self.purge()
        self.assertEqual((result.found, result.deleted), (15, 15))  # 3 filas viejas × 5 tablas
        self.assertEqual(set(self.counts().values()), {3})
        self.assertEqual(min(r['hour'] for r in self.rows(tel_http_hour)), self.NOW.replace(minute=0) - datetime.timedelta(days=1000))

    def test_the_boundary_hour_is_kept_and_the_one_before_goes(self):
        self.seed(1095)  # exactamente en el límite: se conserva
        self.seed(1096)
        self.purge()
        self.assertEqual(set(self.counts().values()), {1})

    def test_dry_run_counts_and_deletes_nothing(self):
        for days in (1200, 1100, 10):
            self.seed(days)
        result = self.purge(dry_run=True)
        self.assertEqual((result.found, result.deleted), (10, 0))
        self.assertEqual(set(self.counts().values()), {3})

    def test_running_it_twice_changes_nothing_the_second_time(self):
        self.seed(1200)
        self.seed(5)
        self.purge()
        again = self.purge()
        self.assertEqual((again.found, again.deleted), (0, 0))

    def test_a_misconfigured_short_retention_cannot_go_below_the_floor(self):
        self.seed(200)
        self.seed(80)
        self.purge(retention=1)  # el suelo es 90 días
        self.assertEqual(set(self.counts().values()), {1})
        self.assertEqual(self.rows(tel_http_hour)[0]['hour'], self.NOW.replace(minute=0) - datetime.timedelta(days=80))

    def test_the_log_offsets_are_not_a_time_series_and_are_left_alone(self):
        with self.engine.begin() as conn:
            conn.execute(tel_log_offset.insert(), [dict(server=SERVER, log_file='app-2020-01-01.jsonl', bytes_read=1, datetime_updated=datetime.datetime(2020, 1, 1))])
        self.purge()
        self.assertEqual(len(self.rows(tel_log_offset)), 1)

    def test_an_expired_time_budget_stops_it_and_says_so(self):
        self.seed(1200)
        expired = mock.Mock(expired=True)
        result = self.purge(budget=expired)
        self.assertIn('tope de tiempo', result.note)
        self.assertEqual(set(self.counts().values()), {1})

    def test_without_a_warehouse_there_is_nothing_to_purge(self):
        from helpers import Purge
        with mock.patch('helpers.WarehouseEtl.warehouse_engine', return_value=None):
            result = Purge.purge_telemetry(self.NOW, False)
        self.assertEqual((result.found, result.deleted), (0, 0))
        self.assertIn('sin almacén', result.note)

    def test_the_default_run_includes_the_step_only_when_telemetry_is_on(self):
        from helpers import Purge
        with mock.patch.object(Purge.g, 'TELEMETRY_ENABLED', False), mock.patch.object(Purge, '_STEP_FUNCTIONS', {s: mock.Mock(return_value=Purge.StepResult(s)) for s in Purge.STEPS}) as fns:
            Purge.run_purge(dry_run=True, now=self.NOW)
            fns['telemetry'].assert_not_called()
            Purge.run_purge(dry_run=True, steps=['telemetry'], now=self.NOW)
            fns['telemetry'].assert_called_once()
        with mock.patch.object(Purge.g, 'TELEMETRY_ENABLED', True), mock.patch.object(Purge, '_STEP_FUNCTIONS', {s: mock.Mock(return_value=Purge.StepResult(s)) for s in Purge.STEPS}) as fns:
            Purge.run_purge(dry_run=True, now=self.NOW)
            fns['telemetry'].assert_called_once()
