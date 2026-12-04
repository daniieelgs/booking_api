"""helpers/LogSanitizer.py y su uso en globals.log / @log_route (#213): ni credenciales ni datos personales en los logs."""
import contextlib
import io
import json
import logging
import sys
import unittest
from unittest import mock

import werkzeug
from flask import Flask, Response

import globals as app_globals
from helpers import LogSanitizer as ls
from helpers.LoggingMiddleware import log_route

JWT = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c'
EMAIL = 'juan.perez@example.com'
PHONE = '+34 600 99 74 03'


class TestMasks(unittest.TestCase):

    def test_mask_email_keeps_first_letter_and_domain(self):
        self.assertEqual(ls.mask_email(EMAIL), 'j***@example.com')

    def test_mask_email_without_at_is_fully_masked(self):
        self.assertEqual(ls.mask_email('no-es-un-email'), '***')

    def test_mask_phone_keeps_only_last_two_digits_and_separators(self):
        self.assertEqual(ls.mask_phone(PHONE), '+** *** ** ** 03')
        self.assertEqual(ls.mask_phone('600997403'), '*******03')

    def test_mask_short_numbers_completely(self):
        self.assertEqual(ls.mask_phone('1234'), '****')

    def test_mask_name(self):
        self.assertEqual(ls.mask_name('Maria Lopez'), 'M***')
        self.assertEqual(ls.mask_name(''), '***')


class TestRedactText(unittest.TestCase):

    def test_redacts_emails_phones_and_credentials(self):
        text = f'Mail to {EMAIL} phone {PHONE} / 600997403 / 600-99-74-03 jwt {JWT} Authorization: Bearer abc.def password=Secreta123'
        out = ls.redact_text(text)
        for leaked in (EMAIL, '600 99 74', '600997403', '600-99-74-03', JWT, 'abc.def', 'Secreta123'):
            self.assertNotIn(leaked, out)
        self.assertIn('j***@example.com', out)

    def test_redacts_sqlalchemy_style_parameters(self):
        text = f"(pymysql.err.IntegrityError) INSERT INTO booking ... [parameters: ('{EMAIL}', '600997403')]"
        out = ls.redact_text(text)
        self.assertNotIn('juan.perez', out)
        self.assertNotIn('600997403', out)

    def test_does_not_touch_dates_times_ips_uuids_or_ids(self):
        text = ("Searching bookings for local '3' in date '2026-12-04 10:31:07' to '2026-12-05 09:00:00'. "
                "[192.168.100.123] 2026-12-04 2026-12-05 uuid 9f3c1234567890ab1234567890abcdef booking '8123' "
                "[worker_id: 12, status: ['C', 'P']] token expired 2026-12-04T10:31:07.412Z")
        self.assertEqual(ls.redact_text(text), text)

    def test_none_stays_none(self):
        self.assertIsNone(ls.redact_text(None))


class TestSanitizeData(unittest.TestCase):

    def test_sensitive_keys_are_masked_by_name(self):
        data = {'client_email': EMAIL, 'client_tlf': PHONE, 'client_name': 'Maria Lopez', 'comment': 'alergia',
                'password': 'x', 'smtp_password': 'y', 'access_token': 'z', 'service_id': 7, 'datetime': '2026-12-04 10:00'}
        out = ls.sanitize_data(data)
        self.assertEqual(out['client_email'], 'j***@example.com')
        self.assertEqual(out['client_tlf'], '+** *** ** ** 03')
        self.assertEqual(out['client_name'], 'M***')
        self.assertEqual(out['comment'], '***')
        self.assertEqual(out['password'], '***')
        self.assertEqual(out['smtp_password'], '***')
        self.assertEqual(out['access_token'], '***')
        self.assertEqual(out['service_id'], 7)
        self.assertEqual(out['datetime'], '2026-12-04 10:00')

    def test_nested_and_lists(self):
        out = ls.sanitize_data({'bookings': [{'client_email': EMAIL, 'note': 'x'}], 'free': f'escribe a {EMAIL}'})
        self.assertEqual(out['bookings'][0]['client_email'], 'j***@example.com')
        self.assertNotIn(EMAIL, json.dumps(out))

    def test_multidict_args(self):
        from werkzeug.datastructures import MultiDict
        out = ls.sanitize_data(MultiDict([('email', EMAIL), ('status', 'C'), ('status', 'P')]))
        self.assertEqual(out, {'email': 'j***@example.com', 'status': ['C', 'P']})

    def test_size_is_bounded(self):
        out = ls.sanitize_data({'k': 'a' * 5000, 'l': list(range(500))})
        self.assertLess(len(json.dumps(out)), 1500)

    def test_deep_nesting_is_cut(self):
        deep = cur = {}
        for _ in range(20):
            cur['x'] = {}
            cur = cur['x']
        self.assertIn('...', json.dumps(ls.sanitize_data(deep)))


class TestRequestAndResponseDescription(unittest.TestCase):

    def setUp(self):
        self.app = Flask(__name__)

    def test_headers_use_an_allow_list(self):
        headers = {'Authorization': f'Bearer {JWT}', 'Cookie': 'sid=secret', 'X-Api-Key': 'k', 'Content-Type': 'application/json', 'Host': 'api'}
        with self.app.test_request_context('/x', headers=headers):
            from flask import request
            out = ls.safe_headers(request.headers)
        self.assertEqual(set(k.lower() for k in out), {'content-type', 'host'})

    def test_request_does_not_dump_body_values_or_credentials(self):
        body = {'client_name': 'Maria Lopez', 'client_email': EMAIL, 'client_tlf': PHONE, 'comment': 'secreto'}
        with self.app.test_request_context('/booking?email=' + EMAIL + '&status=C', method='POST', json=body,
                                           headers={'Authorization': f'Bearer {JWT}'}):
            from flask import request
            out = ls.describe_request(request)
        dumped = json.dumps(out)
        for leaked in (JWT, 'Bearer', 'Maria', EMAIL, '600 99', 'secreto'):
            self.assertNotIn(leaked, dumped)
        self.assertEqual(out['auth'], 'present')
        self.assertEqual(out['json_fields'], ['client_email', 'client_name', 'client_tlf', 'comment'])
        self.assertEqual(out['args'], {'email': 'j***@example.com', 'status': 'C'})

    def test_request_without_credentials_and_with_invalid_json(self):
        with self.app.test_request_context('/x', method='POST', data='{no es json', content_type='application/json'):
            from flask import request
            out = ls.describe_request(request)
        self.assertEqual(out['auth'], 'none')
        self.assertNotIn('json_fields', out)

    def test_success_response_body_is_not_logged(self):
        response = Response(json.dumps([{'client_email': EMAIL, 'client_name': 'Maria'}]), status=200, mimetype='application/json')
        out = ls.describe_response(response)
        self.assertNotIn('error', out)
        self.assertNotIn('Maria', json.dumps(out))

    def test_error_response_message_is_logged_redacted(self):
        response = Response(json.dumps({'message': f'No booking for {EMAIL}'}), status=404, mimetype='application/json')
        out = ls.describe_response(response)
        self.assertEqual(out['error'], {'message': 'No booking for j***@example.com'})

    def test_error_response_that_is_not_json(self):
        response = Response(f'Error con {EMAIL}', status=500, mimetype='text/plain')
        self.assertNotIn(EMAIL, json.dumps(ls.describe_response(response)))


class _SyncThread:
    """Ejecuta el hilo de `log()` en el acto para poder inspeccionar el resultado sin esperas."""

    def __init__(self, target=None, args=(), **_):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


class TestLogFunction(unittest.TestCase):

    def setUp(self):
        self.app = Flask(__name__)
        self.stream = io.StringIO()
        handler = logging.StreamHandler(self.stream)
        self.logger = logging.getLogger('test_log_sanitizer')
        self.logger.setLevel(logging.DEBUG)
        self.logger.handlers = [handler]
        self.logger.propagate = False
        self._old_logger = app_globals.logger
        app_globals.setLogger(self.logger)
        self.addCleanup(lambda: app_globals.setLogger(self._old_logger) if self._old_logger else setattr(app_globals, 'logger', None))

    def _log(self, *args, **kwargs):
        out = io.StringIO()
        with mock.patch.object(app_globals.threading, 'Thread', _SyncThread), contextlib.redirect_stdout(out):
            app_globals.log(*args, **kwargs)
        return self.stream.getvalue() + out.getvalue()

    def assertClean(self, text, *leaked):
        for item in leaked:
            self.assertNotIn(item, text)

    def test_request_log_has_no_credentials_or_personal_data(self):
        body = {'client_name': 'Maria Lopez', 'client_email': EMAIL, 'client_tlf': PHONE, 'password': 'Secreta123'}
        with self.app.test_request_context('/api/v1/booking', method='POST', json=body, headers={'Authorization': f'Bearer {JWT}'}):
            from flask import request
            written = self._log('Request received', uuid='u1', request=request, save_cache=True)
        self.assertIn('Request received', written)
        self.assertClean(written, JWT, 'Bearer', 'Maria', EMAIL, '600 99', 'Secreta123')

    def test_response_log_has_no_personal_data_for_success_and_masks_errors(self):
        ok = Response(json.dumps([{'client_email': EMAIL}]), status=200, mimetype='application/json')
        bad = Response(json.dumps({'message': f'Invalid {EMAIL}'}), status=400, mimetype='application/json')
        with self.app.test_request_context('/api/v1/booking'):
            from flask import request
            written = self._log('Response generated', uuid='u2', request=request, response=ok, save_cache=True)
            written += self._log('Response generated', uuid='u3', request=request, response=bad, save_cache=True)
        self.assertClean(written, EMAIL, 'juan.perez')
        self.assertIn('j***@example.com', written)

    def test_free_text_and_errors_are_redacted(self):
        written = self._log(f'Sending mail to {EMAIL} phone {PHONE}', uuid='u4', level='ERROR',
                            error=Exception(f'fallo con {EMAIL} y token={JWT}'), save_cache=True)
        self.assertClean(written, EMAIL, '600 99', JWT)
        self.assertIn('Sending mail to j***@example.com', written)

    def test_log_without_request_keeps_normal_messages(self):
        written = self._log("Booking '8123' created for local '3'", uuid='u5', save_cache=True)
        self.assertIn("Booking '8123' created for local '3'", written)


class TestLogRoute(unittest.TestCase):

    def test_unhandled_exception_traceback_is_redacted(self):
        app = Flask(__name__)

        @log_route
        def handler(_uuid=None):
            raise ValueError(f'boom {EMAIL} token={JWT}')

        err = io.StringIO()
        out = io.StringIO()
        with app.test_request_context('/x'), mock.patch.object(app_globals.threading, 'Thread', _SyncThread), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            with self.assertRaises(ValueError):
                handler()
        for stream in (err.getvalue(), out.getvalue()):
            self.assertNotIn(EMAIL, stream)
            self.assertNotIn(JWT, stream)
        self.assertIn('ValueError', err.getvalue())

    def test_http_exception_is_still_raised(self):
        app = Flask(__name__)

        @log_route
        def handler(_uuid=None):
            raise werkzeug.exceptions.NotFound(f'no hay {EMAIL}')

        with app.test_request_context('/x'), mock.patch.object(app_globals.threading, 'Thread', _SyncThread), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(werkzeug.exceptions.NotFound):
                handler()
        self.assertNotIn(EMAIL, out.getvalue())


if __name__ == '__main__':
    unittest.main()
