"""Informe de telemetría (#225): percentiles desde el histograma, y las preguntas del issue (qué local carga más, horas punta, endpoints, semana contra
semana, ventana de mantenimiento) con datos sembrados. Almacén en SQLite en memoria."""
import datetime
import importlib.util
import json
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from helpers import TelemetryReport as tr
from helpers.TelemetrySchema import LATENCY_COLUMNS, tel_health_hour, tel_http_hour, tel_queue_hour, telemetry_metadata

ROOT = Path(__file__).resolve().parents[2]
A, B = 'a' * 32, 'b' * 32
MADRID = ZoneInfo('Europe/Madrid')
NOW = datetime.datetime(2030, 6, 20, 12, 30)  # jueves


def http_row(hour, requests=10, local=A, route='/api/v1/booking/<int:booking_id>', method='GET', server='primary', ms=10.0, bucket='lat_le_25', db_ms=2.0,
             errors=0, errors4=0):
    hist = {c: 0 for c in LATENCY_COLUMNS}
    hist[bucket] = requests
    return dict(hour=hour, server=server, local_id=local, route=route, method=method, requests=requests, status_2xx=requests - errors - errors4,
                status_3xx=0, status_4xx=errors4, status_5xx=errors, duration_ms_sum=ms * requests, db_ms_sum=db_ms * requests, db_queries=requests * 3,
                response_bytes=requests * 100, **hist)


class ReportCase(unittest.TestCase):

    def setUp(self):
        self.engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        telemetry_metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)

    def insert(self, table, rows):
        with self.engine.begin() as conn:
            conn.execute(table.insert(), rows)


class TestPercentile(unittest.TestCase):

    def hist(self, **by_column):
        return [by_column.get(c, 0) for c in LATENCY_COLUMNS]

    def test_no_data_has_no_percentile(self):
        self.assertEqual(tr.percentile(self.hist(), 0.95), (None, False))

    def test_it_interpolates_inside_the_bucket(self):
        counts = self.hist(lat_le_5=50, lat_le_10=50)
        self.assertEqual(tr.percentile(counts, 0.25), (2.5, False))
        self.assertEqual(tr.percentile(counts, 0.75), (7.5, False))
        self.assertEqual(tr.percentile(counts, 1.0), (10.0, False))

    def test_a_single_bucket_stays_within_its_bounds(self):
        low, high = tr.percentile(self.hist(lat_le_100=10), 0.01)[0], tr.percentile(self.hist(lat_le_100=10), 0.99)[0]
        self.assertTrue(50 <= low <= high <= 100)

    def test_percentiles_are_monotonic(self):
        counts = self.hist(lat_le_5=30, lat_le_25=40, lat_le_250=20, lat_le_1000=9, lat_inf=1)
        values = [tr.percentile(counts, q)[0] for q in (0.1, 0.5, 0.9, 0.95, 0.99, 0.999)]
        self.assertEqual(values, sorted(values))

    def test_the_open_ended_bucket_is_reported_as_greater_than_not_invented(self):
        self.assertEqual(tr.percentile(self.hist(lat_le_5=90, lat_inf=10), 0.99), (5000.0, True))
        self.assertEqual(tr.percentile(self.hist(lat_le_5=90, lat_inf=10), 0.5)[1], False)

    def test_it_combines_across_hours_by_summing_counters(self):
        one = self.hist(lat_le_5=10)
        two = self.hist(lat_le_1000=10)
        merged = [a + b for a, b in zip(one, two)]
        p50, _ = tr.percentile(merged, 0.5)
        self.assertLessEqual(p50, 5)
        self.assertGreater(tr.percentile(merged, 0.9)[0], 500)


class TestLoadByLocal(ReportCase):

    def test_the_heaviest_local_comes_first_with_its_share(self):
        hour = datetime.datetime(2030, 6, 19, 10)
        self.insert(tel_http_hour, [http_row(hour, 100, A, ms=50, db_ms=30), http_row(hour, 900, B, ms=100, db_ms=60),
                                    http_row(hour, 50, '-', route='/api/v1/public', ms=5, db_ms=1)])
        rows = tr.load_by_local(self.engine, hour, hour + datetime.timedelta(hours=1))
        self.assertEqual([r['local_id'] for r in rows], [B, A, '-'])
        self.assertEqual(rows[0]['requests'], 900)
        self.assertAlmostEqual(sum(r['share_requests'] for r in rows), 100, delta=0.2)
        self.assertGreater(rows[0]['share_db_ms_total'], rows[1]['share_db_ms_total'])
        self.assertEqual(rows[0]['db_queries'], 2700)

    def test_it_filters_by_server_and_period(self):
        hour = datetime.datetime(2030, 6, 19, 10)
        self.insert(tel_http_hour, [http_row(hour, 10, A, server='primary'), http_row(hour, 20, A, server='secondary'),
                                    http_row(hour - datetime.timedelta(days=40), 99, A)])
        rows = tr.load_by_local(self.engine, hour, hour + datetime.timedelta(hours=1), server='secondary')
        self.assertEqual([(r['local_id'], r['requests']) for r in rows], [(A, 20)])


class TestActivity(ReportCase):

    def test_the_peak_and_valley_are_in_local_time(self):
        # El lunes 17 jun 2030 a las 08:00 UTC son las 10:00 en Madrid (verano, UTC+2): ahí está la punta.
        monday = datetime.datetime(2030, 6, 17, 8)
        rows = [http_row(monday, 200)] + [http_row(monday + datetime.timedelta(hours=h), 10) for h in range(1, 12)]
        self.insert(tel_http_hour, rows)
        result = tr.activity_by_hour(self.engine, monday, monday + datetime.timedelta(days=1), MADRID)
        self.assertEqual((result['peak']['weekday'], result['peak']['hour'], result['peak']['avg_requests']), ('lunes', 10, 200.0))
        self.assertEqual(result['valley']['avg_requests'], 0.0)
        self.assertEqual(len(result['weekday_hour']), 7)
        self.assertEqual(result['hour_of_day'][10], round(200 / 7, 1))

    def test_it_averages_per_occurrence_of_the_slot(self):
        # Dos lunes a las 10:00 locales: 100 y 300 peticiones -> media 200 por ocurrencia.
        first = datetime.datetime(2030, 6, 10, 8)
        self.insert(tel_http_hour, [http_row(first, 100), http_row(first + datetime.timedelta(days=7), 300)])
        result = tr.activity_by_hour(self.engine, first, first + datetime.timedelta(days=8), MADRID)
        self.assertEqual(result['weekday_hour'][0][10], 200.0)

    def test_no_data(self):
        self.assertEqual(tr.activity_by_hour(self.engine, NOW - datetime.timedelta(days=1), NOW, MADRID)['peak'], None)


class TestEndpoints(ReportCase):

    def test_busiest_and_slowest_are_different_questions(self):
        hour = datetime.datetime(2030, 6, 19, 10)
        self.insert(tel_http_hour, [http_row(hour, 1000, route='/api/v1/fast', bucket='lat_le_10'), http_row(hour, 50, route='/api/v1/slow', bucket='lat_le_2500'),
                                    http_row(hour, 5, route='/api/v1/rare-but-slow', bucket='lat_le_5000')])
        args = (self.engine, hour, hour + datetime.timedelta(hours=1))
        self.assertEqual(tr.busiest_endpoints(*args)[0]['route'], '/api/v1/fast')
        slowest = tr.slowest_endpoints(*args)
        self.assertEqual(slowest[0]['route'], '/api/v1/slow')
        self.assertNotIn('/api/v1/rare-but-slow', [e['route'] for e in slowest])  # menos de 20 peticiones: el percentil no significa nada

    def test_errors_and_the_database_share_are_reported(self):
        hour = datetime.datetime(2030, 6, 19, 10)
        self.insert(tel_http_hour, [http_row(hour, 100, errors=7, errors4=3, ms=20, db_ms=5)])
        (e,) = tr.busiest_endpoints(self.engine, hour, hour + datetime.timedelta(hours=1))
        self.assertEqual((e['errors_5xx'], e['errors_4xx'], e['avg_ms']), (7, 3, 20.0))
        self.assertEqual(e['db_ms_total'] / e['duration_ms_total'], 0.25)


class TestWeekOverWeek(ReportCase):

    def seed(self, now_bucket, before_bucket, route='/api/v1/x'):
        hour = NOW.replace(minute=0)
        self.insert(tel_http_hour, [http_row(hour - datetime.timedelta(days=2), 100, route=route, bucket=now_bucket),
                                    http_row(hour - datetime.timedelta(days=9), 100, route=route, bucket=before_bucket)])

    def test_slower_today_shows_a_positive_change_per_route_and_overall(self):
        self.seed('lat_le_250', 'lat_le_50')
        result = tr.week_over_week(self.engine, NOW)
        self.assertGreater(result['p95_change_pct'], 100)
        self.assertEqual(result['routes'][0]['route'], '/api/v1/x')
        self.assertGreater(result['routes'][0]['p95_change_pct'], 100)
        self.assertEqual((result['current']['requests'], result['previous']['requests']), (100, 100))

    def test_faster_today_is_negative(self):
        self.seed('lat_le_10', 'lat_le_100')
        self.assertLess(tr.week_over_week(self.engine, NOW)['p95_change_pct'], -50)

    def test_the_windows_do_not_overlap_and_older_data_is_ignored(self):
        hour = NOW.replace(minute=0)
        self.insert(tel_http_hour, [http_row(hour - datetime.timedelta(days=20), 500, bucket='lat_inf')])
        result = tr.week_over_week(self.engine, NOW)
        self.assertEqual((result['current']['requests'], result['previous']['requests']), (0, 0))
        self.assertIsNone(result['p95_change_pct'])

    def test_a_route_without_enough_requests_in_both_weeks_is_not_compared(self):
        hour = NOW.replace(minute=0)
        self.insert(tel_http_hour, [http_row(hour - datetime.timedelta(days=2), 5, route='/r', bucket='lat_le_250'),
                                    http_row(hour - datetime.timedelta(days=9), 5, route='/r', bucket='lat_le_5')])
        self.assertEqual(tr.week_over_week(self.engine, NOW)['routes'], [])


class TestMaintenanceWindow(ReportCase):

    def seed_two_weeks(self, busy=lambda local: True):
        """Dos semanas de tráfico cada hora local de 10 a 20 (en UTC 8-18) y casi nada de noche."""
        start = datetime.datetime(2030, 6, 3)  # lunes 00:00 UTC
        rows = []
        for h in range(14 * 24):
            hour = start + datetime.timedelta(hours=h)
            local = hour.replace(tzinfo=datetime.timezone.utc).astimezone(MADRID)
            rows.append(http_row(hour, 100 if 10 <= local.hour < 20 else (1 if local.hour != 4 else 0)))
        self.insert(tel_http_hour, rows)
        return start, start + datetime.timedelta(days=14)

    def test_the_quietest_hour_of_the_week_is_recommended_in_local_time(self):
        since, until = self.seed_two_weeks()
        result = tr.maintenance_windows(self.engine, since, until, MADRID)
        self.assertEqual(result['windows'][0]['hour'], 4)
        self.assertEqual(result['windows'][0]['avg_requests'], 0.0)
        self.assertEqual(result['windows'][0]['occurrences'], 2)
        self.assertFalse(result['queue_data'])
        self.assertEqual(result['weeks_observed'], 2.0)

    def test_an_hour_where_a_queue_had_messages_is_penalized(self):
        since, until = self.seed_two_weeks()
        quiet = tr.maintenance_windows(self.engine, since, until, MADRID, top=1)['windows'][0]
        # La cola `default` tuvo 7 mensajes justo en esa hora local (02:00 UTC = 04:00 en Madrid) un día concreto.
        weekday_index = ('lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo').index(quiet['weekday'])
        day = datetime.datetime(2030, 6, 3 + weekday_index, 2)
        self.insert(tel_queue_hour, [dict(hour=day, server='primary', queue='default', samples=60, depth_sum=100, depth_max=7)])
        result = tr.maintenance_windows(self.engine, since, until, MADRID, top=1)
        self.assertTrue(result['queue_data'])
        self.assertNotEqual((result['windows'][0]['weekday'], result['windows'][0]['hour']), (quiet['weekday'], quiet['hour']))
        self.assertEqual(result['windows'][0]['queue_max'], 0)

    def test_an_hour_with_an_unhealthy_sample_is_penalized(self):
        since, until = self.seed_two_weeks()
        quiet = tr.maintenance_windows(self.engine, since, until, MADRID, top=1)['windows'][0]
        weekday_index = ('lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo').index(quiet['weekday'])
        day = datetime.datetime(2030, 6, 3 + weekday_index, 2)
        self.insert(tel_health_hour, [dict(hour=day, server='primary', samples=60, ok=50, degraded=10, error=0, critical=0)])
        best = tr.maintenance_windows(self.engine, since, until, MADRID, top=1)['windows'][0]
        self.assertNotEqual((best['weekday'], best['hour']), (quiet['weekday'], quiet['hour']))

    def test_no_data(self):
        self.assertEqual(tr.maintenance_windows(self.engine, NOW - datetime.timedelta(days=7), NOW, MADRID)['windows'], [])


class TestFullReportAndScript(ReportCase):

    def script(self):
        spec = importlib.util.spec_from_file_location('telemetry_report_script', ROOT / 'scripts' / 'telemetry_report.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def seed(self):
        hour = NOW.replace(minute=0) - datetime.timedelta(days=1)
        rows = [http_row(hour + datetime.timedelta(hours=h), 50 + h, local=A if h % 2 else B, bucket='lat_le_100') for h in range(10)]
        self.insert(tel_http_hour, rows)

    def test_the_report_answers_every_question(self):
        self.seed()
        data = tr.report(self.engine, NOW, days=30)
        self.assertEqual(set(data), {'period', 'load_by_local', 'activity', 'busiest_endpoints', 'slowest_endpoints', 'week_over_week', 'maintenance'})
        self.assertEqual({r['local_id'] for r in data['load_by_local']}, {A, B})
        self.assertIsNotNone(data['activity']['peak'])
        self.assertTrue(data['maintenance']['windows'])
        json.dumps(data)  # serializable

    def test_the_text_and_json_outputs_of_the_script(self):
        self.seed()
        script = self.script()
        text = script.run(script.parse_args(['--days', '30', '--tz', 'Europe/Madrid']), engine=self.engine, now=NOW)
        for heading in ('1. Carga por local', '2. Actividad', '3. Endpoints más usados', '4. Endpoints más lentos', '5. Esta semana contra la anterior',
                        '6. Ventana de mantenimiento'):
            self.assertIn(heading, text)
        self.assertIn(A, text)
        as_json = json.loads(script.run(script.parse_args(['--json', '--server', 'primary']), engine=self.engine, now=NOW))
        self.assertEqual(as_json['period']['server'], 'primary')

    def test_the_script_with_no_data_says_so_instead_of_failing(self):
        script = self.script()
        text = script.run(script.parse_args([]), engine=self.engine, now=NOW)
        self.assertIn('Sin datos', text)

    def test_the_report_is_read_only(self):
        self.seed()
        before = [len(c) for c in (self.engine.connect().execute(tel_http_hour.select()).all(),)]
        tr.report(self.engine, NOW)
        self.assertEqual([len(self.engine.connect().execute(tel_http_hour.select()).all())], before)
