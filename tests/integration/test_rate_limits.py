"""Límites de peticiones y protección anti-abuso (#204, docs/rate-limits.md): límite por IP, tope de reservas activas por contacto, rango de fechas
y límite por sesión de `/stats`. Todo apagado por defecto."""
import datetime
import pytz
from unittest import mock

import globals as g
from app import db
from helpers import RateLimit, RequestLimits
from helpers.ContactLimits import active_bookings_of_contact
from models.client import ClientModel
from models.local import LocalModel
from tests.integration.test_absent import A, B, AbsentCase, at
from tests.unit.log_support import capture_logs

PUBLIC_GET = f'/api/v1/booking/local/{A}?date=2030-06-01'
CREATE = f'/api/v1/booking/local/{A}'


class Limited(AbsentCase):
    """Con el limitador en `enforce` y límites bajos; cada test cambia lo que necesite."""
    mode = 'enforce'

    def setUp(self):
        super().setUp()
        for name, value in (('RATE_LIMIT_MODE', self.mode), ('RATE_LIMIT_PUBLIC_READ_PER_MINUTE', 3), ('RATE_LIMIT_PUBLIC_WRITE_PER_MINUTE', 2),
                            ('RATE_LIMIT_BOOKING_CREATE_PER_HOUR', 2), ('RATE_LIMIT_FILES_PER_MINUTE', 4), ('RATE_LIMIT_AUTH_FACTOR', 5)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, url, ip='203.0.113.7', headers=None):
        return self.client.get(url, headers=headers, environ_base={'REMOTE_ADDR': ip})

    def post(self, url, ip='203.0.113.7', body=None, headers=None):
        return self.client.post(url, json=body if body is not None else {}, headers=headers, environ_base={'REMOTE_ADDR': ip})


class TestClassification(AbsentCase):

    def test_buckets(self):
        c = RequestLimits.classify
        self.assertEqual(c('GET', '/api/v1/booking/local/x'), 'read')
        self.assertEqual(c('HEAD', '/api/v1/service'), 'read')
        self.assertEqual(c('PUT', '/api/v1/booking'), 'write')
        self.assertEqual(c('POST', '/api/v1/booking'), 'write')
        self.assertEqual(c('POST', '/api/v1/booking/local/abc'), 'booking-create')
        self.assertEqual(c('GET', '/api/v1/booking/local/abc'), 'read')
        self.assertEqual(c('POST', '/api/v1/booking/local/abc/week'), 'write')
        self.assertEqual(c('GET', '/public/img/a.png'), 'files')
        self.assertEqual(c('POST', '/api/v1/local/login'), 'login')
        self.assertEqual(c('GET', '/api/v1/local/login'), 'read')
        self.assertEqual(c('POST', '/api/v1/privacy/link-status'), 'write')  # la privacidad también entra: sus límites propios se suman

    def test_exempt(self):
        c = RequestLimits.classify
        for method, path in (('GET', '/health'), ('GET', '/version'), ('GET', '/openapi.json'), ('OPTIONS', '/api/v1/booking/local/x'), ('GET', '/swagger-ui')):
            self.assertIsNone(c(method, path), (method, path))

    def test_an_unknown_mode_is_off(self):
        with mock.patch.object(g, 'RATE_LIMIT_MODE', 'banana'):
            self.assertEqual(RequestLimits.mode(), 'off')
        with mock.patch.object(g, 'RATE_LIMIT_MODE', ' ENFORCE '):
            self.assertEqual(RequestLimits.mode(), 'enforce')


class TestIpLimit(Limited):

    def test_off_by_default_never_blocks(self):
        with mock.patch.object(g, 'RATE_LIMIT_MODE', 'off'):
            self.assertEqual({self.get(PUBLIC_GET).status_code for _ in range(10)} & {429}, set())

    def test_reads_over_the_limit_get_429_with_retry_after(self):
        codes = [self.get(PUBLIC_GET).status_code for _ in range(5)]
        self.assertNotIn(429, codes[:3])
        self.assertEqual(codes[3:], [429, 429])
        r = self.get(PUBLIC_GET)
        self.assertEqual(r.status_code, 429)
        self.assertGreaterEqual(int(r.headers['Retry-After']), 1)
        self.assertEqual(r.json['code'], 429)

    def test_the_limit_is_per_ip(self):
        for _ in range(4):
            self.get(PUBLIC_GET)
        self.assertEqual(self.get(PUBLIC_GET).status_code, 429)
        self.assertNotEqual(self.get(PUBLIC_GET, ip='203.0.113.8').status_code, 429)

    def test_ipv6_addresses_share_the_limit_by_64(self):
        for i in range(4):
            self.get(PUBLIC_GET, ip=f'2001:db8:1:2::{i + 1}')
        self.assertEqual(self.get(PUBLIC_GET, ip='2001:db8:1:2:ffff::9').status_code, 429)
        self.assertNotEqual(self.get(PUBLIC_GET, ip='2001:db8:1:3::1').status_code, 429)

    def test_writes_have_their_own_stricter_bucket(self):
        codes = [self.client.put('/api/v1/booking', json={}, environ_base={'REMOTE_ADDR': '203.0.113.7'}).status_code for _ in range(3)]
        self.assertEqual(codes[2], 429)
        self.assertNotEqual(self.get(PUBLIC_GET).status_code, 429)  # las lecturas siguen su cubo

    def test_an_authorization_header_does_not_lift_the_limit_only_raises_it(self):
        headers = self.owner()
        codes = [self.get(PUBLIC_GET, headers=headers).status_code for _ in range(15)]
        self.assertNotIn(429, codes)  # 3 x 5 = 15 permitidas
        self.assertEqual(self.get(PUBLIC_GET, headers=headers).status_code, 429)
        self.assertNotEqual(self.get(PUBLIC_GET).status_code, 429)  # otro cubo: sin cabecera sigue su propio contador

    def test_a_garbage_authorization_header_is_limited_too(self):
        headers = {'Authorization': 'Bearer nonsense'}
        codes = [self.get(PUBLIC_GET, headers=headers).status_code for _ in range(16)]
        self.assertEqual(codes[-1], 429)

    def test_creating_a_booking_has_a_per_hour_limit_regardless_of_the_header(self):
        for headers in (None, self.owner()):
            RateLimit.reset_memory()
            codes = [self.post(CREATE, headers=headers).status_code for _ in range(3)]
            self.assertEqual(codes[2], 429, headers)
            self.assertNotEqual(codes[1], 429)

    def test_login_has_its_own_per_hour_bucket_and_the_header_does_not_raise_it(self):
        with mock.patch.object(g, 'RATE_LIMIT_LOGIN_PER_HOUR', 3):
            for headers in (None, {'Authorization': 'Bearer x'}):
                RateLimit.reset_memory()
                codes = [self.post('/api/v1/local/login', headers=headers).status_code for _ in range(4)]
                self.assertEqual(codes[3], 429, headers)
                self.assertNotIn(429, codes[:3])

    def test_exempt_paths_are_never_counted(self):
        for url in ('/health', '/version'):
            self.assertNotIn(429, [self.get(url).status_code for _ in range(12)])
        for _ in range(12):
            r = self.client.options(PUBLIC_GET, environ_base={'REMOTE_ADDR': '203.0.113.7'})
            self.assertNotEqual(r.status_code, 429)
        self.assertNotEqual(self.get(PUBLIC_GET).status_code, 429)  # nada de lo anterior gastó el cubo de lecturas

    def test_a_zero_limit_disables_its_bucket(self):
        with mock.patch.object(g, 'RATE_LIMIT_PUBLIC_READ_PER_MINUTE', 0):
            self.assertNotIn(429, [self.get(PUBLIC_GET).status_code for _ in range(8)])

    def test_the_429_is_logged_as_a_request_and_once_per_minute_as_an_event(self):
        with capture_logs() as logs:
            for _ in range(8):
                self.get(PUBLIC_GET)
            limited = logs.entries(event='ratelimit.limited')
            requests = [e for e in logs.entries(event='http.request') if e['data'].get('status') == 429 or e.get('status') == 429]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]['data']['bucket'], 'ip-read')
        self.assertNotIn('203.0.113.7', str(limited[0]))  # el evento no lleva la IP
        self.assertEqual(len(requests), 5)

    def test_ipv4_mapped_addresses_are_the_ipv4_not_one_shared_bucket(self):
        self.assertEqual(RateLimit.ip_key('::ffff:203.0.113.5'), '203.0.113.5')
        self.assertNotEqual(RateLimit.ip_key('::ffff:203.0.113.5'), RateLimit.ip_key('::ffff:198.51.100.9'))
        for i in range(4):
            self.get(PUBLIC_GET, ip='::ffff:203.0.113.5')
        self.assertEqual(self.get(PUBLIC_GET, ip='::ffff:203.0.113.5').status_code, 429)
        self.assertNotEqual(self.get(PUBLIC_GET, ip='::ffff:198.51.100.9').status_code, 429)

    def test_after_a_redis_failure_the_limiter_is_skipped_without_touching_redis_again(self):
        connect = mock.Mock(side_effect=ConnectionError('down'))
        with mock.patch('helpers.RateLimit.is_redis_test_mode', return_value=False), mock.patch('helpers.RateLimit.create_redis_connection', connect):
            codes = [self.get(PUBLIC_GET).status_code for _ in range(6)]
        self.assertNotIn(429, codes)
        self.assertEqual(connect.call_count, 1)  # el cortocircuito evita esperar a Redis en cada petición

    def test_the_limiter_has_its_own_fast_redis_client(self):
        import redis
        from helpers import Database
        Database._limiter_pool = None
        with mock.patch.object(Database, 'is_redis_test_mode', return_value=False):
            pool = Database.create_limiter_connection().connection_pool
        Database._limiter_pool = None
        kwargs = pool.connection_kwargs
        self.assertLessEqual(kwargs['socket_timeout'], 0.5)
        self.assertLessEqual(kwargs['socket_connect_timeout'], 0.5)
        self.assertNotIn('retry', kwargs)

    def test_the_counter_key_is_created_with_its_expiry_in_one_transaction(self):
        import fakeredis
        fake = fakeredis.FakeRedis()
        with mock.patch('helpers.RateLimit.is_redis_test_mode', return_value=False), mock.patch('helpers.RateLimit.create_redis_connection', return_value=fake):
            for _ in range(3):
                verdict = RateLimit.hit('probe', 'k', 2, 60)
        self.assertFalse(verdict.allowed)
        keys = fake.keys('ratelimit:probe:*')
        self.assertEqual(len(keys), 1)
        self.assertTrue(0 < fake.ttl(keys[0]) <= 60)
        self.assertEqual(int(fake.get(keys[0])), 3)

    def test_redis_down_lets_requests_through(self):
        with mock.patch('helpers.RateLimit.is_redis_test_mode', return_value=False), mock.patch('helpers.RateLimit.create_redis_connection', side_effect=ConnectionError('x')):
            codes = [self.get(PUBLIC_GET).status_code for _ in range(8)]
        self.assertNotIn(429, codes)
        self.assertNotIn(503, codes)


class TestLogMode(Limited):
    mode = 'log'

    def test_it_counts_and_logs_but_never_blocks(self):
        with capture_logs() as logs:
            codes = [self.get(PUBLIC_GET).status_code for _ in range(8)]
            would = logs.entries(event='ratelimit.would_limit')
            blocked = logs.entries(event='ratelimit.limited')
        self.assertNotIn(429, codes)
        self.assertEqual((len(would), len(blocked)), (1, 0))


class TestStatsLimit(AbsentCase):

    def test_stats_are_limited_per_local_session_whatever_the_ip(self):
        with mock.patch.object(g, 'RATE_LIMIT_STATS_PER_MINUTE', 2):
            codes = [self.client.get('/api/v1/stats/dashboard?include=kpis', headers=self.owner(), environ_base={'REMOTE_ADDR': f'203.0.113.{i}'}).status_code
                     for i in range(1, 5)]
            other = self.client.get('/api/v1/stats/dashboard?include=kpis', headers=self.owner(B)).status_code
        self.assertNotIn(429, codes[:2])
        self.assertEqual(codes[2:], [429, 429])
        self.assertNotEqual(other, 429)

    def test_it_can_be_turned_off(self):
        with mock.patch.object(g, 'RATE_LIMIT_STATS_PER_MINUTE', 0):
            self.assertNotIn(429, [self.client.get('/api/v1/stats/dashboard?include=kpis', headers=self.owner()).status_code for _ in range(5)])

    def test_a_worker_is_refused_before_counting(self):
        with mock.patch.object(g, 'RATE_LIMIT_STATS_PER_MINUTE', 1):
            codes = [self.client.get('/api/v1/stats/dashboard?include=kpis', headers=self.worker(self.eva)).status_code for _ in range(3)]
        self.assertEqual(set(codes), {403})


class ContactCase(AbsentCase):

    def link(self, booking_id, phone_norm='34600111222', local_id=A):
        client = ClientModel.query.filter_by(local_id=local_id, phone_norm=phone_norm).first()
        if client is None:
            client = ClientModel(local_id=local_id, phone_norm=phone_norm, datetime_created=datetime.datetime(2030, 1, 1))
            db.session.add(client)
            db.session.flush()
        b = db.session.get(__import__('models.booking', fromlist=['BookingModel']).BookingModel, booking_id)
        b.client_id = client.id
        db.session.commit()

    def local(self, local_id=A):
        return LocalModel.query.get(local_id)


class TestActiveBookingsOfContact(ContactCase):

    def test_the_email_matches_ignoring_case_and_spaces(self):
        self.booking('C', at(2))
        self.assertEqual(active_bookings_of_contact(self.local(), '  SECRETO@Example.com ', None), 1)
        self.assertEqual(active_bookings_of_contact(self.local(), 'otro@example.com', None), 0)

    def test_the_phone_matches_whatever_its_format(self):
        b = self.booking('C', at(2))
        self.link(b)
        for raw in ('600111222', '+34 600 111 222', '0034-600-111-222', '34600111222'):
            self.assertEqual(active_bookings_of_contact(self.local(), None, raw), 1, raw)
        self.assertEqual(active_bookings_of_contact(self.local(), None, '600999888'), 0)

    def test_a_booking_matching_both_counts_once(self):
        b = self.booking('C', at(2))
        self.link(b)
        self.assertEqual(active_bookings_of_contact(self.local(), 'secreto@example.com', '600111222'), 1)

    def test_pending_and_confirmed_future_bookings_count_and_the_rest_do_not(self):
        for status, days in (('C', 2), ('P', 3), ('X', 4), ('N', 5), ('D', -2), ('C', -3)):
            self.booking(status, at(days))
        self.assertEqual(active_bookings_of_contact(self.local(), 'secreto@example.com', None), 2)

    def test_a_booking_in_progress_still_counts_and_one_that_ended_does_not(self):
        # Hora de reloj del local (Europe/Madrid), no la del proceso: en CI el reloj es UTC y la prueba fallaba en invierno.
        now = datetime.datetime.now(pytz.timezone('Europe/Madrid')).replace(tzinfo=None)
        self.booking('C', now - datetime.timedelta(minutes=10), minutes=60)
        self.booking('C', now - datetime.timedelta(hours=5), minutes=30)
        self.assertEqual(active_bookings_of_contact(self.local(), 'secreto@example.com', None), 1)

    def test_bookings_made_by_the_staff_do_not_count(self):
        for days, origin in ((2, 'O'), (3, 'S'), (4, 'A'), (5, 'W')):
            b = self.booking('C', at(days))
            self.link(b)
            db.session.execute(db.text('update booking set origin = :origin where id = :id'), {'origin': origin, 'id': b})
        db.session.commit()
        self.assertEqual(active_bookings_of_contact(self.local(), 'secreto@example.com', None), 1)
        self.assertEqual(active_bookings_of_contact(self.local(), None, '600111222'), 1)

    def test_other_locals_bookings_do_not_count(self):
        self.booking('C', at(2), worker=self.workers[B][0])
        self.assertEqual(active_bookings_of_contact(self.local(A), 'secreto@example.com', None), 0)
        self.assertEqual(active_bookings_of_contact(self.local(B), 'secreto@example.com', None), 1)

    def test_no_contact_data_counts_nothing(self):
        self.booking('C', at(2))
        self.assertEqual(active_bookings_of_contact(self.local(), None, None), 0)
        self.assertEqual(active_bookings_of_contact(self.local(), '', 'basura'), 0)


class TestContactCapOnThePublicBooking(ContactCase):
    BODY = {'client_name': 'Cliente Nuevo', 'client_email': 'Secreto@example.com', 'client_tlf': '600111222', 'datetime_init': None, 'services_ids': [1]}

    def body(self, **kw):
        return {**self.BODY, 'datetime_init': at(5).strftime('%Y-%m-%dT%H:%M:%S'), **kw}

    def post(self, **kw):
        return self.client.post(CREATE, json=self.body(**kw))

    def test_off_by_default(self):
        for _ in range(3):
            self.booking('C', at(2))
        self.assertNotEqual(self.post().json.get('message', ''), CapMessage.text)

    def test_over_the_cap_it_is_a_409_with_a_generic_message_and_no_booking_is_created(self):
        for _ in range(2):
            self.booking('C', at(2))
        before = db.session.execute(db.text('select count(*) from booking')).scalar()
        with mock.patch.object(g, 'BOOKING_MAX_ACTIVE_PER_CONTACT', 2), capture_logs() as logs:
            r = self.post()
            raw = logs.raw()
        self.assertEqual(r.status_code, 409, r.json)
        self.assertIn('too many active bookings', r.json['message'])
        self.assertNotIn('phone', r.json['message'].replace('phone or email', ''))
        self.assertEqual(db.session.execute(db.text('select count(*) from booking')).scalar(), before)
        for secret in ('secreto@example.com', 'Secreto@example.com', '600111222', 'Cliente Nuevo', 'Cliente Secreto'):
            self.assertNotIn(secret, raw)

    def test_the_phone_alone_triggers_it_even_with_another_email(self):
        b = self.booking('C', at(2))
        self.link(b)
        with mock.patch.object(g, 'BOOKING_MAX_ACTIVE_PER_CONTACT', 1):
            r = self.post(client_email='otra@example.com', client_tlf='+34600111222')
        self.assertEqual(r.status_code, 409, r.json)

    def test_under_the_cap_it_goes_on_and_is_not_refused_for_this_reason(self):
        self.booking('C', at(2))
        with mock.patch.object(g, 'BOOKING_MAX_ACTIVE_PER_CONTACT', 2):
            r = self.post()
        self.assertNotIn('too many active bookings', (r.json or {}).get('message', ''))

    def test_the_staff_creating_bookings_has_no_cap(self):
        for _ in range(3):
            self.booking('C', at(2))
        with mock.patch.object(g, 'BOOKING_MAX_ACTIVE_PER_CONTACT', 1):
            r = self.client.post('/api/v1/booking', json=self.body(), headers=self.owner())
        self.assertNotIn('too many active bookings', (r.json or {}).get('message', ''))


class CapMessage:
    text = 'There are too many active bookings for this phone or email. Wait until one of them has passed or cancel it.'


class TestPublicDateRange(AbsentCase):
    URL = f'/api/v1/booking/local/{A}'

    def test_a_range_over_the_maximum_is_422(self):
        r = self.client.get(f'{self.URL}?datetime_init=2030-01-01 00:00:00&datetime_end=2030-06-01 00:00:00')
        self.assertEqual(r.status_code, 422, r.json)
        self.assertIn('62 days', r.json['message'])

    def test_a_range_within_the_maximum_works_and_one_day_too(self):
        self.assertIn(self.client.get(f'{self.URL}?datetime_init=2030-01-01 00:00:00&datetime_end=2030-02-15 00:00:00').status_code, (200, 204))
        self.assertIn(self.client.get(f'{self.URL}?date=2030-01-01').status_code, (200, 204))

    def test_the_limit_is_configurable_and_zero_disables_it(self):
        with mock.patch.object(g, 'PUBLIC_BOOKING_RANGE_MAX_DAYS', 0):
            self.assertIn(self.client.get(f'{self.URL}?datetime_init=2020-01-01 00:00:00&datetime_end=2030-06-01 00:00:00').status_code, (200, 204))
        with mock.patch.object(g, 'PUBLIC_BOOKING_RANGE_MAX_DAYS', 3):
            self.assertEqual(self.client.get(f'{self.URL}?datetime_init=2030-01-01 00:00:00&datetime_end=2030-01-10 00:00:00').status_code, 422)

    def test_the_week_view_validates_days(self):
        for days, expected in ((3, (200, 204)), (31, (200, 204)), (32, (400,)), (0, (400,)), (-5, (400,)), ('abc', (400, 422)), (10 ** 12, (400, 422))):
            r = self.client.get(f'{self.URL}/week?date=2030-01-01&days={days}')
            self.assertIn(r.status_code, expected, (days, r.status_code, r.json))
        self.assertIn(self.client.get(f'{self.URL}/week?date=2030-01-01').status_code, (200, 204))

    def test_a_date_that_overflows_is_a_400_not_a_500(self):
        for view in ('week', 'all/week'):
            r = self.client.get(f'/api/v1/booking/{"local/" + A + "/" if view == "week" else ""}{view if view != "week" else "week"}?date=9999-12-31&days=7', headers=self.owner() if view != 'week' else None)
            self.assertEqual(r.status_code, 400, (view, r.status_code, r.json))

    def test_the_month_view_is_bounded_by_its_nature(self):
        self.assertIn(self.client.get(f'{self.URL}/month?date=2030-02-10').status_code, (200, 204))

    def test_the_staff_lists_keep_working_over_a_long_range(self):
        r = self.client.get('/api/v1/booking/all?datetime_init=2020-01-01 00:00:00&datetime_end=2030-06-01 00:00:00', headers=self.owner())
        self.assertIn(r.status_code, (200, 204), r.json)

    def test_the_staff_week_view_accepts_days_now(self):
        r = self.client.get('/api/v1/booking/all/week?date=2030-01-01&days=10', headers=self.owner())
        self.assertIn(r.status_code, (200, 204), r.json)


class TestPublicResponsesCarryNoClientData(AbsentCase):

    def test_availability_reads_expose_no_name_phone_or_email(self):
        self.booking('C', at(2))
        day = at(2).strftime('%Y-%m-%d')
        for url in (f'/api/v1/booking/local/{A}?date={day}', f'/api/v1/booking/local/{A}/week?date={day}', f'/api/v1/booking/local/{A}/month?date={day}'):
            r = self.client.get(url)
            text = r.get_data(as_text=True)
            for secret in ('Cliente Secreto', 'secreto@example.com', '600111222', 'no copiar'):
                self.assertNotIn(secret, text, url)
