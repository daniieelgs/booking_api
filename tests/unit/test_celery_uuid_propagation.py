"""Con un worker de Celery real (broker en memoria): el uuid de quien encola llega a la tarea sin tocar la llamada (#216)."""
import unittest

from celery import Celery
from celery.contrib.testing.worker import start_worker

import globals as app_globals
from celery_app import celery_logging  # noqa: F401  (conecta las señales)
from helpers import StructuredLog
from tests.unit.log_support import capture_logs

app = Celery('uuid_propagation_test', broker='memory://', backend='cache+memory://')
app.conf.task_always_eager = False


@app.task(name='uuid_propagation_test.probe')
def probe():
    app_globals.log('dentro de la tarea')
    return 'ok'


@app.task(name='uuid_propagation_test.boom')
def boom():
    raise RuntimeError('fallo dentro de la tarea')


class TestCeleryUuidPropagation(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ctx = start_worker(app, pool='solo', perform_ping_check=False, loglevel='ERROR')
        cls.ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.__exit__(None, None, None)

    def test_the_flow_uuid_reaches_the_task_and_its_lifecycle_lines(self):
        with capture_logs(level='DEBUG', service='worker') as logs:
            token = StructuredLog.bind(uuid='req-from-the-api')
            try:
                result = probe.delay()
            finally:
                StructuredLog.reset(token)
            self.assertEqual(result.get(timeout=20), 'ok')
            entries = [e for e in logs.entries() if e['event'] in ('task.started', 'app.message', 'task.finished')
                       and e['msg'] in ('Task started', 'dentro de la tarea', 'Task finished')]
        self.assertEqual([e['event'] for e in entries], ['task.started', 'app.message', 'task.finished'])
        for e in entries:
            self.assertEqual(e['uuid'], 'req-from-the-api')
            self.assertEqual(e['task_id'], result.id)
        self.assertIsInstance(entries[-1]['duration_ms'], float)

    def test_a_task_enqueued_outside_a_flow_gets_its_own_uuid(self):
        with capture_logs(level='DEBUG', service='worker') as logs:
            result = probe.delay()
            result.get(timeout=20)
            inside = [e for e in logs.entries() if e['msg'] == 'dentro de la tarea'][0]
        self.assertEqual(len(inside['uuid']), 32)

    def test_a_failing_task_leaves_task_failed_with_the_traceback_and_the_same_uuid(self):
        with capture_logs(level='DEBUG', service='worker') as logs:
            token = StructuredLog.bind(uuid='req-fail')
            try:
                result = boom.delay()
            finally:
                StructuredLog.reset(token)
            with self.assertRaises(RuntimeError):
                result.get(timeout=20)
            failed = logs.entries('error', event='task.failed')[0]
        self.assertEqual((failed['uuid'], failed['level']), ('req-fail', 'ERROR'))
        self.assertIn('RuntimeError: fallo dentro de la tarea', failed['error']['stack'])

    def test_the_context_is_clean_after_the_task(self):
        with capture_logs(level='DEBUG', service='worker') as logs:
            probe.delay().get(timeout=20)
            app_globals.log('fuera de la tarea')
            self.assertNotIn('uuid', [e for e in logs.entries() if e['msg'] == 'fuera de la tarea'][0])


if __name__ == '__main__':
    unittest.main()
