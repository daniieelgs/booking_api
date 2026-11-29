"""`scripts/smoke_test.sh` (F1.13): la comprobación de `REMINDER_ENABLED` por servidor y del worker de recordatorios, y que sin esas opciones se
comporta como siempre. Se ejecuta el script de verdad contra un servidor HTTP falso (`/health`, `/version`) y un `docker` simulado en el PATH."""
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def find_bash():
    """El `bash` con el que ejecutar el script. En Windows se usa el lanzador de Git (`Git\bin\bash.exe`): el `bash` del PATH puede ser el de
    WSL o el de `usr\bin`, que no ven el servidor local ni las rutas de Windows igual."""
    if os.name != 'nt':
        return shutil.which('bash')
    git = shutil.which('git')
    for parent in (Path(git).resolve().parents if git else []):
        candidate = parent / 'bin' / 'bash.exe'
        if candidate.exists():
            return str(candidate)
    return None


BASH = find_bash()

FAKE_DOCKER = """#!/usr/bin/env bash
# docker exec <contenedor> python -c "..."  |  docker exec <contenedor> celery ... inspect ping
case "$*" in
  *"import globals"*)
    echo "[2030-01-01 10:00:00] [INFO] - [APP]: Starting the application."
    [ -n "$FAKE_ENABLED" ] && echo "REMINDERS=$FAKE_ENABLED" ;;
  *"inspect ping"*)
    echo "-> ${FAKE_NODE:-celery@host}: OK"
    echo "        pong" ;;
esac
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = {'/health': b'{"status": "ok"}', '/version': b'{"version": "1.1.0"}'}.get(self.path)
        self.send_response(200 if body else 404)
        self.end_headers()
        self.wfile.write(body or b'')

    def log_message(self, *args):
        pass


@unittest.skipUnless(BASH and shutil.which('curl'), 'needs a native bash (Git Bash on Windows) and curl')
class TestSmokeScript(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_address[1]}'
        cls.bin = tempfile.mkdtemp()
        shim = Path(cls.bin) / 'docker'
        shim.write_text(FAKE_DOCKER, newline='\n')
        shim.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.bin, ignore_errors=True)

    def run_script(self, *args, enabled=None, node=None):
        env = {**os.environ, 'PATH': self.bin + os.pathsep + os.environ['PATH']}
        env.pop('FAKE_ENABLED', None)
        if enabled is not None:
            env['FAKE_ENABLED'] = enabled
        if node is not None:
            env['FAKE_NODE'] = node
        # ruta relativa desde la raíz: en Windows las barras invertidas se pierden al pasarle una ruta absoluta a bash
        done = subprocess.run([BASH, 'scripts/smoke_test.sh', '--url', self.url, *args], env=env, cwd=ROOT, capture_output=True, text=True,
                              timeout=60)
        return done.returncode, done.stdout + done.stderr

    def test_without_the_reminder_options_it_behaves_as_before(self):
        code, out = self.run_script('--expect-version', '1.1.0')

        self.assertEqual(code, 0, out)
        self.assertIn('SMOKE TEST PASSED', out)
        self.assertNotIn('REMINDER', out)

    def test_expecting_off_passes_when_the_switch_is_off(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'off', enabled='off')

        self.assertEqual(code, 0, out)
        self.assertIn('REMINDER_ENABLED is off on this server', out)

    def test_expecting_off_fails_when_the_switch_is_on(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'off', enabled='on')

        self.assertEqual(code, 1, out)
        self.assertIn("REMINDER_ENABLED is 'on' on this server, expected off", out)
        self.assertIn('SMOKE TEST FAILED', out)

    def test_expecting_on_passes_with_the_switch_on_and_the_reminders_worker_answering(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'on', enabled='on', node='reminders@host')

        self.assertEqual(code, 0, out)
        self.assertIn('reminders worker (reminders@host) answers ping', out)

    def test_expecting_on_fails_when_only_the_email_worker_answers(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'on', enabled='on', node='celery@host')

        self.assertEqual(code, 1, out)
        self.assertIn('no reminders worker answered ping', out)

    def test_expecting_on_fails_when_the_switch_is_off(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'on', enabled='off', node='reminders@host')

        self.assertEqual(code, 1, out)
        self.assertIn("REMINDER_ENABLED is 'off' on this server, expected on", out)

    def test_expecting_off_does_not_need_the_reminders_worker_to_answer(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'off', enabled='off', node='celery@host')

        self.assertEqual(code, 0, out)
        self.assertNotIn('answers ping', out)

    def test_an_unreadable_switch_is_a_failure_not_a_pass(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'off')  # el contenedor no imprime nada útil

        self.assertEqual(code, 1, out)
        self.assertIn("'unknown'", out)

    def test_expect_reminders_needs_a_container_to_look_in(self):
        code, out = self.run_script('--expect-reminders', 'off')

        self.assertEqual(code, 1, out)
        self.assertIn('--expect-reminders needs --reminder-worker', out)

    def test_an_invalid_value_is_a_usage_error(self):
        code, out = self.run_script('--expect-reminders', 'maybe')

        self.assertEqual(code, 2, out)

    def test_the_log_noise_printed_by_the_app_does_not_confuse_the_reading(self):
        code, out = self.run_script('--reminder-worker', 'rw', '--expect-reminders', 'on', enabled='on', node='reminders@host')

        self.assertEqual(code, 0, out)  # el shim imprime una línea de log antes del valor
