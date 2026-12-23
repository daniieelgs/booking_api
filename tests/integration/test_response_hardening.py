"""Cabeceras de seguridad (helpers/SecurityHeaders.py) y mensajes de error de JWT sin detalles de la librería."""
import io

import jwt as pyjwt
from flask_jwt_extended import create_access_token
from flask_testing import TestCase

from app import create_app, db
from globals import PARAM_FILE_NAME
from helpers.SecurityHeaders import JSON_CSP
from tests.config_test import config_test, getUrl
from tests.configure_local_base import LocalBase

PNG = b'\x89PNG\r\n\x1a\n-fake-image-bytes'
HTML = b'<html><head><title>Subject</title></head><body>Hello</body></html>'
ORIGIN = 'https://www.sublimebarberia.com'
NEW_HEADERS = ('X-Content-Type-Options', 'X-Frame-Options', 'Content-Security-Policy')
INVALID = {'error': 'invalid_token', 'message': 'The token is invalid.'}
MISSING = {'error': 'token_unauthorized', 'message': 'Missing Authorization Header'}

PROTECTED = '/api/v1/booking/all'


class HardeningCase(TestCase):

    def create_app(self):
        self.locals = []
        return create_app(config_test)

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.local = LocalBase(self.client, config_test.ADMIN_TOKEN, self.assertEqual)
        self.local.create_local(-1, set_local_settings=False, set_smtp_settings=False)
        self.locals.extend(self.local.locals)
        self.local_id = self.local.local['id']

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def upload(self, kind, filename, content, mimetype):
        r = self.client.post(getUrl('files', kind), data={PARAM_FILE_NAME: (io.BytesIO(content), filename, mimetype)},
                             headers={'Authorization': f'Bearer {self.local.refresh_token}'}, content_type='multipart/form-data')
        self.assertEqual(r.status_code, 201)
        return r.json['url']


class TestSecurityHeaders(HardeningCase):

    def assert_hardened(self, response):
        self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(response.headers['Content-Security-Policy'], JSON_CSP)

    def test_json_responses_carry_the_headers(self):
        r = self.client.get(getUrl('local', self.local_id))
        self.assertEqual(r.status_code, 200)
        self.assert_hardened(r)

    def test_error_responses_carry_the_headers(self):
        for url, status in ((PROTECTED, 401), ('/does-not-exist', 404)):
            r = self.client.get(url)
            self.assertEqual(r.status_code, status)
            self.assertEqual(r.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(r.headers['X-Frame-Options'], 'DENY')

    def test_cross_origin_requests_from_the_website_still_work(self):
        r = self.client.get(getUrl('local', self.local_id), headers={'Origin': ORIGIN})
        self.assertIn(r.headers['Access-Control-Allow-Origin'], ('*', ORIGIN))
        self.assertNotIn('Cross-Origin-Resource-Policy', r.headers)

    def test_booking_preflight_still_works(self):
        r = self.client.options(getUrl('booking', 'local', self.local_id), headers={
            'Origin': ORIGIN, 'Access-Control-Request-Method': 'POST', 'Access-Control-Request-Headers': 'content-type'})
        self.assertEqual(r.status_code, 200)
        self.assertIn(r.headers['Access-Control-Allow-Origin'], ('*', ORIGIN))
        self.assertIn('POST', r.headers['Access-Control-Allow-Methods'])
        self.assertEqual(r.headers['Access-Control-Allow-Headers'].lower(), 'content-type')

    def test_public_files_are_left_untouched(self):
        # Una imagen con un tipo MIME equivocado se ve hoy en la web: con `nosniff` un navegador podría bloquearla
        for url in (self.upload('logos', 'logo.png', PNG, 'application/octet-stream'), self.upload('pages', 'email_confirmed.html', HTML, 'text/html')):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            for header in NEW_HEADERS:
                self.assertNotIn(header, r.headers)

    def test_swagger_ui_has_no_content_security_policy(self):
        r = self.client.get('/swagger-ui')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('Content-Security-Policy', r.headers)


class TestJwtErrorMessages(HardeningCase):

    def get(self, authorization=None):
        r = self.client.get(PROTECTED, headers={'Authorization': authorization} if authorization else None)
        self.assertEqual(r.status_code, 401)
        return r.json

    def test_every_invalid_token_gets_the_same_body(self):
        forged = pyjwt.encode({'sub': 'x'}, 'another-secret-that-is-long-enough-0123', algorithm='HS256')
        unsigned = pyjwt.encode({'sub': 'x'}, None, algorithm='none')
        wrong_type = create_access_token(identity=self.local_id)  # el endpoint pide un token de refresco
        for token in ('x', 'a.b.c', forged, unsigned, wrong_type):
            self.assertEqual(self.get(f'Bearer {token}'), INVALID, token)

    def test_missing_or_unsupported_credentials_get_the_same_body(self):
        for authorization in (None, 'Basic zzz'):
            self.assertEqual(self.get(authorization), MISSING, authorization)
