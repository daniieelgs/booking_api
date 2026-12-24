"""Topes anti-DoS (#322, docs/rate-limits.md): techo anti-flood por IP, tamaño del cuerpo y factor de sesión solo con un token válido."""
import datetime
import time
from unittest import mock

from flask_jwt_extended import create_access_token

import globals as g
from helpers.security import generateTokens
from tests.integration.test_absent import A, AbsentCase
from tests.unit.log_support import capture_logs

PUBLIC_GET = f'/api/v1/booking/local/{A}?date=2030-06-01'
CREATE = f'/api/v1/booking/local/{A}'
IP = '203.0.113.7'


class Protected(AbsentCase):
    settings = {}

    def setUp(self):
        super().setUp()
        for name, value in self.settings.items():
            self.patch_setting(name, value)

    def patch_setting(self, name, value):
        patcher = mock.patch.object(g, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, url=PUBLIC_GET, ip=IP, headers=None):
        return self.client.get(url, headers=headers, environ_base={'REMOTE_ADDR': ip})

    def post(self, url=CREATE, ip=IP, headers=None, **kwargs):
        return self.client.post(url, headers=headers, environ_base={'REMOTE_ADDR': ip}, **kwargs)


class TestFloodCeiling(Protected):
    settings = {'RATE_LIMIT_FLOOD_MODE': 'enforce', 'RATE_LIMIT_FLOOD_PER_10_SECONDS': 5, 'RATE_LIMIT_MODE': 'off'}

    def test_over_the_ceiling_gets_429_with_retry_after_even_with_the_normal_limit_off(self):
        codes = [self.get().status_code for _ in range(7)]
        self.assertNotIn(429, codes[:5])
        self.assertEqual(codes[5:], [429, 429])
        response = self.get()
        self.assertTrue(1 <= int(response.headers['Retry-After']) <= 10)
        self.assertIn('X-Request-ID', response.headers)
        self.assertNotEqual(self.get(ip='203.0.113.8').status_code, 429)

    def test_every_route_and_method_shares_the_ceiling_and_a_token_does_not_raise_it(self):
        headers = self.owner()
        self.get(headers=headers)
        self.get('/version')
        self.post('/api/v1/local/login', json={})
        self.client.put('/api/v1/booking', json={}, environ_base={'REMOTE_ADDR': IP})
        self.get('/api/v1/nope')
        self.assertEqual(self.get(headers=headers).status_code, 429)

    def test_images_have_their_own_higher_ceiling(self):
        self.patch_setting('RATE_LIMIT_FLOOD_FILES_PER_10_SECONDS', 8)
        codes = [self.get('/public/nothing.png').status_code for _ in range(10)]
        self.assertNotIn(429, codes[:8])
        self.assertEqual(codes[8:], [429, 429])
        self.assertNotEqual(self.get().status_code, 429)  # no gasta el techo de la API

    def test_health_and_preflight_are_not_counted(self):
        for _ in range(8):
            self.assertEqual(self.get('/health').status_code, 200)
            self.assertNotEqual(self.client.options(PUBLIC_GET, environ_base={'REMOTE_ADDR': IP}).status_code, 429)
        self.assertNotEqual(self.get().status_code, 429)

    def test_the_rejections_leave_one_line_per_minute_instead_of_one_per_request(self):
        with capture_logs() as logs:
            for _ in range(12):
                self.get()
            limited = logs.entries(event='ratelimit.limited')
            requests = logs.entries(event='http.request')
        self.assertEqual(len(requests), 5)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]['data']['bucket'], 'ip-flood')
        self.assertIn(IP, str(limited[0]))

    def test_log_mode_reports_but_never_blocks(self):
        self.patch_setting('RATE_LIMIT_FLOOD_MODE', 'log')
        with capture_logs() as logs:
            codes = [self.get().status_code for _ in range(9)]
            would = logs.entries(event='ratelimit.would_limit')
            requests = logs.entries(event='http.request')
        self.assertNotIn(429, codes)
        self.assertEqual(len(would), 1)
        self.assertEqual(len(requests), 9)

    def test_off_an_unknown_mode_or_a_zero_limit_never_block(self):
        for name, value in (('RATE_LIMIT_FLOOD_MODE', 'off'), ('RATE_LIMIT_FLOOD_MODE', 'banana'), ('RATE_LIMIT_FLOOD_PER_10_SECONDS', 0)):
            with self.subTest(name=name, value=value), mock.patch.object(g, name, value):
                self.assertNotIn(429, [self.get().status_code for _ in range(8)])


class TestSessionFactor(Protected):
    settings = {'RATE_LIMIT_MODE': 'enforce', 'RATE_LIMIT_PUBLIC_READ_PER_MINUTE': 2, 'RATE_LIMIT_AUTH_FACTOR': 5}

    def codes(self, headers, times=4):
        return [self.get(headers=headers).status_code for _ in range(times)]

    def test_a_made_up_token_stays_in_the_anonymous_bucket(self):
        self.assertEqual(self.codes({'Authorization': 'Bearer made.up.token'})[2:], [429, 429])
        self.assertEqual(self.get().status_code, 429)  # el mismo cubo que sin cabecera

    def test_an_expired_token_does_not_raise_the_limit(self):
        token = create_access_token(identity=A, expires_delta=datetime.timedelta(seconds=-60))
        self.assertEqual(self.codes({'Authorization': f'Bearer {token}'})[2:], [429, 429])

    def test_the_token_of_a_public_booking_does_not_raise_the_limit(self):
        token = create_access_token(identity=42)  # como el que devuelve la reserva pública: `sub` = id de la reserva
        self.assertEqual(self.codes({'Authorization': f'Bearer {token}'})[2:], [429, 429])

    def test_a_valid_token_raises_the_limit(self):
        self.assertNotIn(429, self.codes(self.owner(), times=10))


class TestBodySize(Protected):
    settings = {'MAX_ANONYMOUS_BODY_BYTES': 2000, 'MAX_UPLOAD_BYTES': 10000}
    report = '/api/v1/report/fallback'

    def body(self, size):
        return {'data': '{"x": "' + 'a' * size + '"}', 'content_type': 'application/json'}

    def test_a_small_anonymous_body_passes(self):
        self.assertNotEqual(self.post(self.report, **self.body(500)).status_code, 413)

    def test_a_large_anonymous_body_is_rejected_on_any_route(self):
        for url in (self.report, CREATE, '/api/v1/local/login'):
            with self.subTest(url=url):
                self.assertEqual(self.post(url, **self.body(3000)).status_code, 413)

    def test_a_made_up_token_does_not_raise_the_size(self):
        self.assertEqual(self.post(self.report, headers={'Authorization': 'Bearer x'}, **self.body(3000)).status_code, 413)

    def test_the_token_of_a_public_booking_does_not_raise_the_size(self):
        headers = {'Authorization': f'Bearer {create_access_token(identity=42)}'}
        self.assertEqual(self.post(self.report, headers=headers, **self.body(3000)).status_code, 413)

    def test_an_expired_staff_session_gets_401_and_not_413(self):
        with self.client.application.app_context():
            token = generateTokens(A, A, refresh_token=True, expire_refresh=datetime.timedelta(seconds=1))
        time.sleep(2.1)
        response = self.post('/api/v1/local/refresh', headers={'Authorization': f'Bearer {token}'}, **self.body(3000))
        self.assertEqual((response.status_code, response.get_json()['error']), (401, 'token_expired'))

    def test_a_session_can_send_more_but_never_over_the_general_maximum(self):
        headers = self.owner()
        self.assertNotEqual(self.post(CREATE, headers=headers, **self.body(3000)).status_code, 413)
        self.assertEqual(self.post(CREATE, headers=headers, **self.body(20000)).status_code, 413)

    def test_an_anonymous_body_without_a_length_is_rejected(self):
        self.assertEqual(self.post(self.report, headers={'Transfer-Encoding': 'chunked'}).status_code, 411)

    def test_zero_disables_each_maximum(self):
        self.patch_setting('MAX_ANONYMOUS_BODY_BYTES', 0)
        self.patch_setting('MAX_UPLOAD_BYTES', 0)
        self.assertNotEqual(self.post(CREATE, **self.body(20000)).status_code, 413)
