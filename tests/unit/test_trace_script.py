"""scripts/trace.py: sigue un flujo por los logs estructurados (#216)."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'scripts', 'trace.py')
spec = importlib.util.spec_from_file_location('trace_script', SCRIPT)
trace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trace)

REQ, MAIL, REM = 'a' * 32, 'b' * 32, 'c' * 32
OTHER = 'd' * 32


def line(ts, uuid, event, msg='m', level='INFO', service='api', **extra):
    return {'ts': ts, 'level': level, 'event': event, 'msg': msg, 'uuid': uuid, 'service': service, **extra}


class TraceTestCase(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='booking-trace-')
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        self.today = today
        self.write('app', today, [
            line(f'{today}T10:00:00.000Z', REQ, 'http.request', 'POST /booking', method='POST', route='/booking', status=200, duration_ms=38.0, booking_id=8123),
            line(f'{today}T10:00:00.010Z', REQ, 'booking.created', booking_id=8123, data={'source': 'public'}),
            line(f'{today}T10:00:00.020Z', REQ, 'email.enqueued', booking_id=8123),
            line(f'{today}T10:00:05.000Z', OTHER, 'booking.created', booking_id=999),  # otra reserva
        ])
        self.write('celery', today, [
            line(f'{today}T10:00:01.000Z', REQ, 'task.started', service='worker', task_id='t1'),
            line(f'{today}T10:00:02.000Z', REQ, 'email.retry', level='WARNING', service='worker', retries=1,
                 error={'type': 'SMTPError', 'message': 'x', 'stack': 'Traceback (most recent call last):\n  File "x.py"\nSMTPError: x'}),
            line(f'{today}T10:00:03.000Z', REQ, 'email.sent', service='worker', booking_id=8123),
        ])
        self.write('reminders', today, [
            line(f'{today}T11:00:00.000Z', REM, 'task.started', service='reminder-worker'),
            line(f'{today}T11:00:01.000Z', REM, 'reminder.sent', service='reminder-worker', origin_uuid=REQ, booking_id=8123),
        ])
        self.write('error', today, [  # duplica lo de WARNING+: no debe contarse dos veces
            line(f'{today}T10:00:02.000Z', REQ, 'email.retry', level='WARNING', service='worker', retries=1)])

    def write(self, name, day, entries):
        with open(os.path.join(self.dir, f'{name}-{day}.jsonl'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(json.dumps(e) for e in entries) + '\n')

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = trace.main(list(args) + ['--dir', self.dir])
        return code, out.getvalue(), err.getvalue()


class TestSelect(TraceTestCase):

    def entries(self):
        return trace.read_entries(trace.find_files(self.dir, 7))[0]

    def test_by_uuid_includes_its_tasks_and_the_reminders_of_that_booking_but_nothing_else(self):
        picked = trace.select(self.entries(), REQ)
        self.assertEqual([e['event'] for e in picked], ['http.request', 'booking.created', 'email.enqueued', 'task.started', 'email.retry',
                                                         'email.sent', 'task.started', 'reminder.sent'])
        self.assertNotIn(OTHER, {e['uuid'] for e in picked})

    def test_by_booking_id_gives_the_whole_life_of_the_booking(self):
        picked = trace.select(self.entries(), '8123')
        self.assertEqual({e['uuid'] for e in picked}, {REQ, REM})
        self.assertIn('reminder.sent', [e['event'] for e in picked])
        self.assertNotIn(OTHER, {e['uuid'] for e in picked})

    def test_by_the_uuid_of_a_reminder_task_finds_its_booking_flow(self):
        picked = trace.select(self.entries(), REM)
        self.assertIn(REQ, {e['uuid'] for e in picked})

    def test_error_files_are_ignored_so_nothing_is_duplicated(self):
        names = [os.path.basename(p) for p in trace.find_files(self.dir, 7)]
        self.assertFalse(any(n.startswith('error-') for n in names))
        self.assertEqual(sum(1 for e in trace.select(self.entries(), REQ) if e['event'] == 'email.retry'), 1)

    def test_unknown_key_finds_nothing(self):
        self.assertEqual(trace.select(self.entries(), 'f' * 32), [])
        self.assertEqual(trace.select(self.entries(), '424242'), [])

    def test_days_window_excludes_old_files(self):
        old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime('%Y-%m-%d')
        self.write('app', old, [line(f'{old}T10:00:00.000Z', REQ, 'booking.created')])
        names = [os.path.basename(p) for p in trace.find_files(self.dir, 7)]
        self.assertNotIn(f'app-{old}.jsonl', names)
        self.assertIn(f'app-{old}.jsonl', [os.path.basename(p) for p in trace.find_files(self.dir, 60)])

    def test_corrupt_and_blank_lines_are_skipped_and_counted(self):
        with open(os.path.join(self.dir, f'app-{self.today}.jsonl'), 'a', encoding='utf-8') as f:
            f.write('{esto no es json\n\n[1,2]\n')
        entries, bad = trace.read_entries(trace.find_files(self.dir, 7))
        self.assertEqual(bad, 1)
        self.assertEqual(len(entries), 9)


class TestCli(TraceTestCase):

    def test_timeline_shows_events_flows_error_stack_and_summary(self):
        code, out, _ = self.run_cli(REQ)
        self.assertEqual(code, 0)
        self.assertIn('http.request', out)
        self.assertIn('email.retry', out)
        self.assertIn('Traceback (most recent call last):', out)  # el stack, indentado, debajo de la línea
        self.assertIn('SMTPError: x', out)
        self.assertIn('8 líneas, 2 flujo(s)', out)
        self.assertIn('1 aviso(s), 0 error(es)', out)
        self.assertIn('último evento: reminder.sent', out)

    def test_json_output_is_the_original_lines(self):
        code, out, _ = self.run_cli('8123', '--json')
        self.assertEqual(code, 0)
        rows = [json.loads(l) for l in out.splitlines()]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]['event'], 'http.request')

    def test_errors_only_hides_info_lines(self):
        _, out, _ = self.run_cli(REQ, '--errors-only')
        self.assertIn('email.retry', out)
        self.assertNotIn('http.request', out)

    def test_nothing_found_exits_1_with_a_message(self):
        code, out, err = self.run_cli('f' * 32)
        self.assertEqual((code, out), (1, ''))
        self.assertIn('Nada para', err)

    def test_missing_directory_exits_2(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = trace.main([REQ, '--dir', os.path.join(self.dir, 'no-existe')])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
