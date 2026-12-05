"""helpers/StructuredLog.py, helpers/RequestLogging.py y celery_app/celery_logging.py (#216)."""
import json
import logging
import multiprocessing
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from flask import Flask, abort, g

import globals as app_globals
from helpers import StructuredLog
from helpers.LoggingMiddleware import log_route
from helpers.RequestLogging import level_for_status, register_request_logging
from tests.unit.log_support import capture_logs

EMAIL = 'juan.perez@example.com'
ISO_UTC = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$')


class TestFormat(unittest.TestCase):

    def test_line_has_the_fixed_fields_and_is_a_single_json_line(self):
        with capture_logs() as logs:
            app_globals.log('Reserva creada', event='booking.created', uuid='u1', booking_id=8123, local_id=3, services=2)
            raw = logs.raw('app')
            entry = logs.entries()[0]
        self.assertEqual(len(raw.strip().splitlines()), 1)
        self.assertRegex(entry['ts'], ISO_UTC)
        self.assertEqual((entry['level'], entry['event'], entry['msg'], entry['uuid']), ('INFO', 'booking.created', 'Reserva creada', 'u1'))
        self.assertEqual((entry['service'], entry['server_name']), ('api', 'test-server'))
        self.assertEqual((entry['booking_id'], entry['local_id']), (8123, 3))
        self.assertEqual(entry['data'], {'services': 2})  # lo que no es un campo fijo va en data

    def test_event_defaults_to_app_message_and_empty_fields_are_omitted(self):
        with capture_logs() as logs:
            app_globals.log('hola', uuid='u1', booking_id=None)
            entry = logs.entries()[0]
        self.assertEqual(entry['event'], 'app.message')
        for absent in ('booking_id', 'data', 'error', 'local_id', 'task_id'):
            self.assertNotIn(absent, entry)

    def test_context_uuid_is_inherited_and_an_explicit_uuid_wins(self):
        with capture_logs() as logs:
            token = StructuredLog.bind(uuid='flow-1', task_id='t-9')
            try:
                app_globals.log('uno')
                app_globals.log('dos', uuid='otro')
            finally:
                StructuredLog.reset(token)
            app_globals.log('tres')
            first, second, third = logs.entries()
        self.assertEqual((first['uuid'], first['task_id']), ('flow-1', 't-9'))
        self.assertEqual(second['uuid'], 'otro')
        self.assertNotIn('uuid', third)

    def test_log_returns_the_uuid_for_old_callers(self):
        with capture_logs():
            self.assertEqual(app_globals.log('x', uuid='abc'), 'abc')
            token = StructuredLog.bind(uuid='ctx')
            try:
                self.assertEqual(app_globals.log('x'), 'ctx')
            finally:
                StructuredLog.reset(token)

    def test_personal_data_in_message_and_data_is_masked(self):
        with capture_logs() as logs:
            app_globals.log(f'Aviso para {EMAIL}', uuid='u1', client_email=EMAIL, tlf='+34 600 99 74 03')
            raw = logs.raw()
        self.assertNotIn(EMAIL, raw)
        self.assertNotIn('600 99 74', raw)

    def test_unicode_is_kept_readable(self):
        with capture_logs() as logs:
            app_globals.log('Reserva cancelada: niño ñandú', uuid='u1')
            self.assertIn('niño ñandú', logs.raw())

    def test_unknown_level_falls_back_to_info(self):
        # helpers/Backup.py llama a log('Log file:', <ruta>) pasando la ruta como nivel: no debe romper
        with capture_logs() as logs:
            app_globals.log('Log file:', 'private/logs/x.log', uuid='u1')
            self.assertEqual(logs.entries()[0]['level'], 'INFO')

    def test_text_format_is_readable(self):
        record = logging.LogRecord('booking_app', logging.ERROR, __file__, 1, 'Algo fallo', None, None)
        record.log_ctx, record.log_fields, record.log_event = {'uuid': 'u1'}, {'booking_id': 5}, 'email.failed'
        record.exc_text = 'Traceback...\nValueError: x'
        line = StructuredLog.TextFormatter('api', 'srv').format(record)
        self.assertIn('ERROR [u1] email.failed - Algo fallo', line)
        self.assertIn('booking_id=5', line)
        self.assertIn('ValueError: x', line)


class TestLevels(unittest.TestCase):

    def test_debug_is_filtered_at_info_and_shown_at_debug(self):
        with capture_logs(level='INFO') as logs:
            app_globals.log('detalle', level='DEBUG', uuid='u1')
            app_globals.log('normal', uuid='u2')
            self.assertEqual([e['msg'] for e in logs.entries()], ['normal'])
        with capture_logs(level='DEBUG') as logs:
            app_globals.log('detalle', level='DEBUG', uuid='u1')
            self.assertEqual([e['msg'] for e in logs.entries()], ['detalle'])

    def test_level_per_component_overrides_the_global_one(self):
        env = {'LOG_LEVEL': 'WARNING', 'LOG_LEVEL_CELERY': 'DEBUG'}
        self.assertEqual(StructuredLog.level_for('api', environ=env), logging.WARNING)
        self.assertEqual(StructuredLog.level_for('worker', environ=env), logging.DEBUG)
        self.assertEqual(StructuredLog.level_for('beat', environ=env), logging.DEBUG)
        self.assertEqual(StructuredLog.level_for('reminder-worker', environ=env), logging.WARNING)
        self.assertEqual(StructuredLog.level_for('reminder-worker', environ={'LOG_LEVEL_REMINDERS': 'error'}), logging.ERROR)

    def test_default_and_invalid_levels(self):
        self.assertEqual(StructuredLog.level_for('api', environ={}), logging.INFO)
        self.assertEqual(StructuredLog.level_for('api', environ={}, default='DEBUG'), logging.DEBUG)
        self.assertEqual(StructuredLog.level_for('api', environ={'LOG_LEVEL': 'VERBOSE'}), logging.INFO)

    def test_there_is_no_trace_level(self):
        # TRACE no existe: un nombre desconocido cae al valor por defecto en lugar de crear un nivel nuevo
        self.assertEqual(StructuredLog._level_no('TRACE', fallback=logging.INFO), logging.INFO)


class TestServiceDetection(unittest.TestCase):

    def test_detects_the_process(self):
        d = StructuredLog.detect_service
        self.assertEqual(d(['gunicorn', 'wsgi:app'], {}), 'api')
        self.assertEqual(d(['celery', '-A', 'make_celery.celery', 'worker', '--loglevel=info', '-Q', 'priority,default'], {}), 'worker')
        self.assertEqual(d(['celery', '-A', 'make_celery.celery', 'worker', '-Q', 'reminders', '-n', 'reminders@%h'], {}), 'reminder-worker')
        self.assertEqual(d(['celery', '-A', 'make_celery.celery', 'beat'], {}), 'beat')
        self.assertEqual(d(['celery', '-A', 'make_celery_reminders.celery', 'beat'], {}), 'reminder-beat')

    def test_env_forces_the_service(self):
        self.assertEqual(StructuredLog.detect_service(['gunicorn'], {'LOG_SERVICE': 'beat'}), 'beat')


class TestFiles(unittest.TestCase):

    def test_each_service_writes_its_own_file_and_errors_also_go_to_error_log(self):
        for service, prefix in (('api', 'app'), ('worker', 'celery'), ('beat', 'celery'), ('reminder-worker', 'reminders')):
            with capture_logs(service=service) as logs:
                app_globals.log('info', uuid='i')
                app_globals.log('warn', level='WARNING', uuid='w')
                app_globals.log('err', level='ERROR', uuid='e', error=ValueError('x'))
                self.assertEqual([e['msg'] for e in logs.entries(prefix)], ['info', 'warn', 'err'], service)
                self.assertEqual([e['msg'] for e in logs.entries('error')], ['warn', 'err'], service)
                self.assertEqual({e['service'] for e in logs.entries()}, {service})

    def test_file_name_has_the_utc_date_and_extension(self):
        with capture_logs() as logs:
            app_globals.log('x', uuid='u')
            logs.entries()
            names = os.listdir(logs.directory)
        self.assertTrue(any(re.fullmatch(r'app-\d{4}-\d{2}-\d{2}\.jsonl', n) for n in names), names)

    def test_threads_never_interleave_lines(self):
        with capture_logs() as logs:
            def worker(n):
                for i in range(150):
                    app_globals.log(f'hilo {n} línea {i}', uuid=f't{n}', event='app.message', n=n, i=i)
            threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            entries = logs.entries('app')
        self.assertEqual(len(entries), 8 * 150)
        for n in range(8):  # y el orden de cada hilo se conserva
            self.assertEqual([e['data']['i'] for e in entries if e['uuid'] == f't{n}'], list(range(150)))

    @unittest.skipIf(sys.platform == 'win32', 'O_APPEND no es atómico para escrituras grandes en Windows; producción es Linux (se verifica allí)')
    def test_processes_append_to_the_same_file_without_corrupting_lines(self):
        directory = tempfile.mkdtemp(prefix='booking-log-mp-')
        script = (
            'import sys; sys.path.insert(0, ".");'
            'from helpers import StructuredLog as S; import globals as g;'
            f'S.configure(service="api", log_dir={directory!r}, to_stdout=False);'
            'p = sys.argv[1]\n'
            'for i in range(100):\n'
            '    try:\n'
            '        raise ValueError("x" * 30000)\n'  # traza grande: más de un búfer de 8 KB
            '    except ValueError as e:\n'
            '        g.log(f"proceso {p} línea {i}", level="ERROR", uuid=p, error=e, i=i)\n'
            'S.flush(); S.shutdown()\n'
        )
        procs = [subprocess.Popen([sys.executable, '-c', script, str(n)], cwd=os.getcwd(), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE) for n in range(4)]
        for p in procs:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err.decode()[-500:])
        total = 0
        for name in os.listdir(directory):
            if name.startswith('app-'):
                with open(os.path.join(directory, name), encoding='utf-8') as f:
                    for line in f:
                        json.loads(line)  # si dos líneas se intercalaran, esto fallaría
                        total += 1
        self.assertEqual(total, 400)


class TestBoundedQueue(unittest.TestCase):

    def test_full_queue_drops_and_counts_without_blocking_or_raising(self):
        q = queue.Queue(maxsize=2)
        handler = StructuredLog.BoundedQueueHandler(q)
        handler.REPORT_EVERY = 0
        logger = logging.getLogger('test_bounded_queue')
        logger.propagate = False
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        for i in range(5):
            logger.info('línea %s', i)
        self.assertEqual((q.qsize(), handler.dropped), (2, 3))
        q.get_nowait()
        q.get_nowait()
        logger.info('otra')  # hay hueco: entra y deja constancia de lo descartado
        names = []
        while not q.empty():
            names.append(getattr(q.get_nowait(), 'log_event', None))
        self.assertIn('log.dropped', names)
        self.assertEqual(handler.dropped, 0)


@unittest.skipUnless(hasattr(os, 'fork'), 'fork solo existe en Linux (Apache/Celery prefork)')
class TestFork(unittest.TestCase):

    def test_child_process_rebuilds_its_listener_and_writes(self):
        with capture_logs() as logs:
            app_globals.log('padre', uuid='p')
            ctx = multiprocessing.get_context('fork')

            def child():
                app_globals.log('hijo', uuid='c')
                StructuredLog.flush()
                StructuredLog.shutdown()

            proc = ctx.Process(target=child)
            proc.start()
            proc.join(30)
            self.assertEqual(proc.exitcode, 0)
            self.assertEqual({e['uuid'] for e in logs.entries('app')}, {'p', 'c'})


class TestThirdPartyLoggers(unittest.TestCase):

    def test_library_logs_go_through_the_same_redacting_pipeline_with_the_flow_uuid(self):
        with capture_logs() as logs:
            token = StructuredLog.bind(uuid='flow-7')
            try:
                logging.getLogger('flask.app').error(f'Exception on /x: fallo con {EMAIL}')
            finally:
                StructuredLog.reset(token)
            entry = logs.entries('error')[0]
        self.assertEqual((entry['event'], entry['uuid']), ('lib.flask.app', 'flow-7'))
        self.assertNotIn(EMAIL, json.dumps(entry))

    def test_library_exception_traceback_is_captured_and_redacted(self):
        with capture_logs() as logs:
            try:
                raise RuntimeError(f'fallo {EMAIL}')
            except RuntimeError:
                logging.getLogger('celery.worker').exception('Algo')
            entry = logs.entries('error')[0]
        self.assertIn('RuntimeError', entry['error']['stack'])
        self.assertNotIn(EMAIL, json.dumps(entry))

    def test_noisy_libraries_are_quiet_and_celery_chatter_is_dropped(self):
        with capture_logs(level='DEBUG') as logs:
            logging.getLogger('werkzeug').info('GET / 200')
            logging.getLogger('celery.app.trace').info('Task x succeeded')
            logging.getLogger('celery.app.trace').error('Task x raised')
            self.assertEqual([e['event'] for e in logs.entries()], ['lib.celery.app.trace'])


def _make_app(propagate=False):
    app = Flask(__name__)
    app.config['PROPAGATE_EXCEPTIONS'] = propagate
    register_request_logging(app)

    @app.get('/items/<int:item_id>')
    def item(item_id):
        return {'id': item_id}

    @app.get('/api/local/<local_id>/thing')
    def thing(local_id):
        return {'ok': True}

    @app.get('/denied')
    def denied():
        abort(401, description='no autorizado')

    @app.get('/bad')
    def bad():
        abort(400, description=f'dato inválido de {EMAIL}')

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.get('/boom')
    @log_route
    def boom(_uuid=None):
        raise RuntimeError(f'fallo {EMAIL}')

    @app.get('/uuid')
    @log_route
    def echo_uuid(_uuid=None):
        return {'uuid': _uuid, 'g': g.log_uuid}

    return app


class TestRequestLogging(unittest.TestCase):

    def test_one_http_request_line_with_template_route_status_duration_and_request_id(self):
        app = _make_app()
        with capture_logs() as logs:
            response = app.test_client().get('/items/987654?email=' + EMAIL, headers={'Authorization': 'Bearer abc.def.ghi'})
            entries = logs.entries(event='http.request')
            raw = logs.raw()
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e['method'], e['route'], e['status'], e['level']), ('GET', '/items/<int:item_id>', 200, 'INFO'))
        self.assertIsInstance(e['duration_ms'], float)
        self.assertEqual(e['uuid'], response.headers['X-Request-ID'])
        self.assertEqual(e['data']['auth'], 'present')
        for leaked in ('987654', EMAIL, 'abc.def.ghi', 'Bearer'):
            self.assertNotIn(leaked, raw)

    def test_request_id_from_the_client_is_ignored(self):
        app = _make_app()
        with capture_logs():
            response = app.test_client().get('/items/1', headers={'X-Request-ID': 'inventado-por-el-cliente'})
        self.assertNotEqual(response.headers['X-Request-ID'], 'inventado-por-el-cliente')
        self.assertEqual(len(response.headers['X-Request-ID']), 32)

    def test_levels_by_status(self):
        self.assertEqual(level_for_status(200, 'GET', '/x'), 'INFO')
        self.assertEqual(level_for_status(404, 'GET', '/x'), 'INFO')
        self.assertEqual(level_for_status(401, 'GET', '/x'), 'WARNING')
        self.assertEqual(level_for_status(403, 'GET', '/x'), 'WARNING')
        self.assertEqual(level_for_status(500, 'GET', '/x'), 'ERROR')
        self.assertEqual(level_for_status(200, 'OPTIONS', '/x'), 'DEBUG')
        self.assertEqual(level_for_status(200, 'GET', '/health'), 'DEBUG')
        self.assertEqual(level_for_status(503, 'GET', '/health'), 'ERROR')

    def test_unmatched_route_never_logs_the_real_path(self):
        app = _make_app()
        with capture_logs() as logs:
            app.test_client().get('/wp-admin/juan.perez@example.com')
            e = logs.entries(event='http.request')[0]
            raw = logs.raw()
        self.assertEqual((e['route'], e['status']), ('unmatched', 404))
        self.assertNotIn('wp-admin', raw)

    def test_local_id_from_the_route(self):
        app = _make_app()
        with capture_logs() as logs:
            app.test_client().get('/api/local/3/thing')
            self.assertEqual(logs.entries(event='http.request')[0]['local_id'], '3')

    def test_error_responses_log_the_redacted_message(self):
        app = _make_app()
        with capture_logs() as logs:
            app.test_client().get('/bad')
            app.test_client().get('/denied')
            bad, denied = logs.entries(event='http.request')
            raw = logs.raw()
        self.assertEqual((bad['status'], denied['status'], denied['level']), (400, 401, 'WARNING'))
        self.assertNotIn(EMAIL, raw)

    def test_health_polling_is_debug(self):
        app = _make_app()
        with capture_logs(level='INFO') as logs:
            app.test_client().get('/health')
            self.assertEqual(logs.entries(event='http.request'), [])
        with capture_logs(level='DEBUG') as logs:
            app.test_client().get('/health')
            self.assertEqual(logs.entries(event='http.request')[0]['level'], 'DEBUG')

    def test_unhandled_error_logs_one_traceback_and_a_500_line(self):
        app = _make_app(propagate=False)
        with capture_logs() as logs:
            response = app.test_client().get('/boom')
            errors = logs.entries('error')
            raw = logs.raw()
        self.assertEqual(response.status_code, 500)
        http_error = [e for e in errors if e['event'] == 'http.error']
        self.assertEqual(len(http_error), 1)
        self.assertIn('RuntimeError', http_error[0]['error']['stack'])
        # Flask no repite la misma traza desde su logger
        self.assertEqual([e for e in errors if e['event'] == 'lib.flask.app'], [])
        request_line = [e for e in errors if e['event'] == 'http.request']
        self.assertEqual((request_line[0]['status'], request_line[0]['level']), (500, 'ERROR'))
        self.assertEqual(http_error[0]['uuid'], request_line[0]['uuid'])
        self.assertNotIn(EMAIL, raw)

    def test_propagated_exception_still_logs_the_request_as_500(self):
        app = _make_app(propagate=True)
        with capture_logs() as logs:
            with self.assertRaises(RuntimeError):
                app.test_client().get('/boom')
            self.assertEqual(logs.entries(event='http.request')[0]['status'], 500)

    def test_log_route_receives_the_flow_uuid(self):
        app = _make_app()
        with capture_logs() as logs:
            response = app.test_client().get('/uuid')
            body = response.get_json()
            self.assertEqual(body['uuid'], body['g'])
            self.assertEqual(body['uuid'], response.headers['X-Request-ID'])
            self.assertEqual(logs.entries(event='http.request')[0]['uuid'], body['uuid'])

    def test_context_does_not_leak_between_requests(self):
        app = _make_app()
        with capture_logs() as logs:
            app.test_client().get('/items/1')
            app_globals.log('fuera de una petición')
            self.assertNotIn('uuid', logs.entries(event='app.message')[0])


class TestCeleryLogging(unittest.TestCase):

    def setUp(self):
        from celery_app import celery_logging
        self.cl = celery_logging

    def _task(self, headers=None, retries=0):
        request = SimpleNamespace(retries=retries, get=lambda key, default=None: (headers or {}).get(key, default))
        return SimpleNamespace(name='celery_app.tasks.send_mail_task', request=request)

    def test_publish_copies_the_current_flow_uuid_to_the_message_headers(self):
        headers = {}
        token = StructuredLog.bind(uuid='req-123')
        try:
            self.cl._propagate_uuid(headers=headers)
        finally:
            StructuredLog.reset(token)
        self.assertEqual(headers, {'log_uuid': 'req-123'})

    def test_publish_outside_a_flow_adds_nothing(self):
        headers = {}
        self.cl._propagate_uuid(headers=headers)
        self.assertEqual(headers, {})

    def test_task_lifecycle_shares_the_request_uuid(self):
        with capture_logs(level='DEBUG') as logs:
            task = self._task({'log_uuid': 'req-123'})
            self.cl._task_started(task_id='tid-1', task=task)
            app_globals.log('Email sent', event='email.sent', booking_id=8123)
            self.cl._task_finished(task_id='tid-1', task=task, state='SUCCESS')
            started, sent, finished = logs.entries()
            after = app_globals.log('fuera')
        self.assertEqual([e['event'] for e in (started, sent, finished)], ['task.started', 'email.sent', 'task.finished'])
        for e in (started, sent, finished):
            self.assertEqual((e['uuid'], e['task_id']), ('req-123', 'tid-1'))
        self.assertIsInstance(finished['duration_ms'], float)
        self.assertEqual(finished['data'], {'task': 'celery_app.tasks.send_mail_task', 'state': 'SUCCESS'})
        self.assertIsNone(after)  # el contexto se limpia al terminar la tarea

    def test_task_without_header_gets_its_own_uuid(self):
        with capture_logs(level='DEBUG') as logs:
            task = self._task()
            self.cl._task_started(task_id='tid-2', task=task)
            self.cl._task_finished(task_id='tid-2', task=task, state='SUCCESS')
            uuid = logs.entries()[0]['uuid']
        self.assertEqual(len(uuid), 32)

    def test_failure_logs_the_full_traceback_and_retry_a_warning(self):
        def fail():
            raise ConnectionError(f'SMTP caído para {EMAIL}')
        try:
            fail()
        except ConnectionError as e:
            exc = e
        with capture_logs(level='DEBUG') as logs:
            task = self._task({'log_uuid': 'u'}, retries=2)
            self.cl._task_started(task_id='tid-3', task=task)
            self.cl._task_retry(request=SimpleNamespace(task='celery_app.tasks.send_mail_task', retries=2), reason=exc)
            self.cl._task_failed(task_id='tid-3', exception=exc, sender=task)
            self.cl._task_finished(task_id='tid-3', task=task, state='FAILURE')
            retry = logs.entries(event='task.retry')[0]
            failed = logs.entries(event='task.failed')[0]
            raw = logs.raw()
        self.assertEqual((retry['level'], retry['retries']), ('WARNING', 2))
        self.assertEqual(failed['level'], 'ERROR')
        self.assertIn('ConnectionError', failed['error']['stack'])
        self.assertIn('in fail', failed['error']['stack'])
        self.assertNotIn(EMAIL, raw)


if __name__ == '__main__':
    unittest.main()


class TestFileOwner(unittest.TestCase):

    def handler(self, **kwargs):
        import tempfile
        directory = tempfile.mkdtemp(prefix='booking-owner-')
        self.addCleanup(lambda: __import__('shutil').rmtree(directory, ignore_errors=True))
        return StructuredLog.DailyFileHandler(directory, 'app', **kwargs)

    def test_new_files_get_the_configured_owner_and_group(self):
        h = self.handler(uid=1000, gid=100)
        with mock.patch('os.fchown', create=True) as fchown:
            h._open_for_today()
        h.close()
        self.assertEqual(fchown.call_args.args[1:], (1000, 100))

    def test_only_the_group_can_be_set(self):
        h = self.handler(gid=100)
        with mock.patch('os.fchown', create=True) as fchown:
            h._open_for_today()
        h.close()
        self.assertEqual(fchown.call_args.args[1:], (-1, 100))

    def test_nothing_is_changed_by_default(self):
        h = self.handler()
        with mock.patch('os.fchown', create=True) as fchown:
            h._open_for_today()
        h.close()
        fchown.assert_not_called()

    def test_a_refused_change_never_stops_the_logs(self):
        h = self.handler(uid=0, gid=0)
        with mock.patch('os.fchown', create=True, side_effect=PermissionError):
            h.emit(logging.LogRecord('x', logging.INFO, __file__, 1, 'hola', (), None))
        h.close()
        self.assertTrue(os.path.getsize(h.path_for(h._day)) > 0)

    def test_configure_passes_the_owner_to_both_files(self):
        real = StructuredLog.DailyFileHandler
        with capture_logs(), mock.patch.object(StructuredLog, 'DailyFileHandler', side_effect=real) as ctor:
            StructuredLog.configure(service='api', log_dir=tempfile.mkdtemp(), to_stdout=False, file_uid=5, file_gid=6)
        self.assertEqual(len(ctor.call_args_list), 2)
        self.assertTrue(all(c.kwargs['uid'] == 5 and c.kwargs['gid'] == 6 for c in ctor.call_args_list))
