"""Healthcheck ligero del worker de recordatorios (`scripts/celery_ping.py`, #179): contesta con el código de salida correcto sin cargar
la app Flask, y el compose de producción lo usa con margen respecto a su `timeout`."""
import importlib.util
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('celery_ping_script', ROOT / 'scripts' / 'celery_ping.py')
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


class FakeCelery:
    """Sustituye a `celery.Celery`: guarda la URL del broker y responde con las `replies` que se le indiquen."""
    replies = {}
    last_broker = None
    last_inspect = None

    def __init__(self, broker=None):
        FakeCelery.last_broker = broker
        self.conf = mock.Mock()
        self.control = mock.Mock()
        self.control.inspect.side_effect = self._inspect

    @staticmethod
    def _inspect(destination, timeout):
        FakeCelery.last_inspect = (destination, timeout)
        return mock.Mock(ping=lambda: FakeCelery.replies)


class TestPing(unittest.TestCase):

    def setUp(self):
        FakeCelery.replies, FakeCelery.last_broker, FakeCelery.last_inspect = {}, None, None
        patcher = mock.patch('celery.Celery', FakeCelery)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch('dotenv.load_dotenv', lambda *a, **k: None)  # no leas el .env real del desarrollador
        env.start()
        self.addCleanup(env.stop)

    def test_the_node_that_answers_is_alive(self):
        FakeCelery.replies = {'reminders@abc': {'ok': 'pong'}}

        self.assertTrue(script.ping('reminders@abc', broker_url='redis://x/0', timeout=7))
        self.assertEqual(FakeCelery.last_inspect, (['reminders@abc'], 7))
        self.assertEqual(FakeCelery.last_broker, 'redis://x/0')

    def test_no_reply_or_another_node_means_not_alive(self):
        for replies in ({}, None, {'celery@other': {'ok': 'pong'}}):
            with self.subTest(replies=replies):
                FakeCelery.replies = replies
                self.assertFalse(script.ping('reminders@abc', broker_url='redis://x/0'))

    def test_the_exit_code_follows_the_ping(self):
        FakeCelery.replies = {'reminders@abc': {'ok': 'pong'}}
        self.assertEqual(script.main(['reminders@abc']), 0)
        FakeCelery.replies = {}
        self.assertEqual(script.main(['reminders@abc', '--timeout', '1']), 1)

    def test_a_broker_error_is_not_alive_and_does_not_crash(self):
        with mock.patch.object(script, 'ping', side_effect=ConnectionError('redis down')):
            self.assertEqual(script.main(['reminders@abc']), 1)

    def test_the_broker_url_comes_from_the_environment(self):
        FakeCelery.replies = {'n': 1}
        with mock.patch.dict('os.environ', {'CELERY_BROKER_URL': 'redis://env-host:6379/5'}):
            script.ping('n')

        self.assertEqual(FakeCelery.last_broker, 'redis://env-host:6379/5')

    def test_it_does_not_load_the_flask_app(self):
        # la razón de ser del script: no construir `app` (eso es lo que tardaba 19-31 s con 0,5 CPU)
        source = (ROOT / 'scripts' / 'celery_ping.py').read_text(encoding='utf-8')

        self.assertNotRegex(source, r'^\s*(from|import)\s+(app|globals|make_celery|db)\b', msg='no debe importar la aplicación')


class TestComposeHealthcheck(unittest.TestCase):

    def test_the_production_healthcheck_has_wide_margin(self):
        body = (ROOT / 'docker' / 'docker-compose.prod.yml').read_text(encoding='utf-8')
        block = body[body.index('  reminder-worker:'):body.index('  reminder-beat:')]
        timeout = int(re.search(r'timeout:\s*(\d+)s', block).group(1))
        ping_wait = int(re.search(r'celery_ping\.py reminders@\$\$HOSTNAME --timeout (\d+)', block).group(1))

        self.assertGreaterEqual(timeout, 60)
        self.assertLess(ping_wait, timeout)  # el ping nunca debe agotar el timeout del healthcheck


if __name__ == '__main__':
    unittest.main()
