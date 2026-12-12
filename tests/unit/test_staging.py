"""Entorno de pruebas del secundario (#252, docs/staging.md), sin Docker: la protección que impide tocar producción, el filtro de emails, el
generador de ficheros de entorno, el orden de migraciones y la forma del compose."""
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import yaml

from helpers import StagingGuard
from helpers.StagingGuard import StagingIsolationError, email_allowed, enforce, isolation_problems
from scripts import staging_env

ROOT = Path(__file__).resolve().parents[2]
STAGING = {'STAGING_MODE': '1'}
GOOD = {'DATABASE_HOST': 'database', 'DATABASE_URI': 'mysql+pymysql://u:p@database:3306/db', 'REDIS_HOST': 'redis',
        'CELERY_BROKER_URL': 'redis://:p@redis:6379/0', 'CELERY_RESULT_BACKEND': 'redis://:p@redis:6379/0',
        'WAREHOUSE_DATABASE_URI': 'mysql+pymysql://u:p@database:3306/booking_dw', 'HOST_BACKUP_API': None}


class TestIsolationGuard(unittest.TestCase):

    def test_off_by_default_even_with_production_hosts(self):
        enforce({**GOOD, 'DATABASE_HOST': 'booking-api.es'}, env={})

    def test_local_services_pass(self):
        self.assertEqual(isolation_problems(GOOD, STAGING), [])
        enforce(GOOD, STAGING)

    def test_sqlite_and_empty_values_are_local(self):
        self.assertEqual(isolation_problems({'DATABASE_URI': 'sqlite:///data.db', 'WAREHOUSE_DATABASE_URI': '', 'REDIS_HOST': 'localhost'}, STAGING), [])

    def test_each_external_destination_is_refused(self):
        for key, value in [('DATABASE_HOST', 'booking-api.es'), ('DATABASE_URI', 'mysql+pymysql://u:p@booking-api.es:3307/db'),
                           ('REDIS_HOST', '10.0.0.5'), ('CELERY_BROKER_URL', 'redis://:p@booking-api.es:6379/0'),
                           ('CELERY_RESULT_BACKEND', 'redis://:p@other.example:6379/0'),
                           ('WAREHOUSE_DATABASE_URI', 'mysql+pymysql://u:p@booking-api.es/booking_dw'), ('HOST_BACKUP_API', 'https://backup.example')]:
            with self.subTest(key=key):
                with self.assertRaises(StagingIsolationError):
                    enforce({**GOOD, key: value}, STAGING)

    def test_the_error_never_contains_passwords(self):
        try:
            enforce({**GOOD, 'DATABASE_URI': 'mysql+pymysql://user:SECRETPW@booking-api.es:3307/db'}, STAGING)
        except StagingIsolationError as error:
            self.assertNotIn('SECRETPW', str(error))
            self.assertIn('booking-api.es', str(error))
        else:
            self.fail('debía rechazar el host')

    def test_the_local_host_list_is_configurable(self):
        env = {**STAGING, 'STAGING_LOCAL_HOSTS': 'db-test, redis-test'}
        self.assertEqual(isolation_problems({'DATABASE_HOST': 'db-test', 'REDIS_HOST': 'redis-test'}, env), [])
        self.assertTrue(isolation_problems({'DATABASE_HOST': 'database'}, env))

    def _import_globals(self, **env):
        full = {**os.environ, **env}
        return subprocess.run([sys.executable, '-c', 'import globals'], cwd=ROOT, env=full, capture_output=True, text=True, timeout=120)

    def test_the_process_does_not_start_with_the_production_database(self):
        # El caso real: el .env del servidor apunta al primario y globals.py lo carga con override=True.
        bad = self._import_globals(STAGING_MODE='1', DATABASE_URI='mysql+pymysql://u:p@booking-api.es:3307/db')
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('StagingIsolationError', bad.stderr)
        good = self._import_globals(STAGING_MODE='1', DATABASE_URI='sqlite:///x.db')
        self.assertEqual(good.returncode, 0, good.stderr)

    def test_the_api_declares_itself_staging(self):
        code = ("from app import create_app\n"
                "app = create_app()\n"
                "r = app.test_client().get('/health')\n"
                "print('HEADER=' + str(r.headers.get('X-Environment')))\n")
        env = {**os.environ, 'STAGING_MODE': '1', 'DATABASE_URI': 'sqlite:///data_staging_test.db'}
        out = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        self.assertIn('HEADER=staging', out.stdout, out.stderr[-500:])


class TestEmailFilter(unittest.TestCase):

    def test_everything_is_delivered_outside_staging(self):
        self.assertTrue(email_allowed('cliente@real.es', env={}))

    def test_only_the_allowlist_receives(self):
        env = {**STAGING, 'STAGING_EMAIL_ALLOWLIST': 'yo@dominio.es, @interno.es'}
        self.assertTrue(email_allowed('YO@dominio.es', env))
        self.assertTrue(email_allowed('Nombre <alguien@interno.es>', env))
        self.assertFalse(email_allowed('cliente@real.es', env))
        self.assertFalse(email_allowed('otro@dominio.es', env))

    def test_one_real_recipient_blocks_the_whole_message(self):
        env = {**STAGING, 'STAGING_EMAIL_ALLOWLIST': 'yo@dominio.es'}
        self.assertFalse(email_allowed('yo@dominio.es, cliente@real.es', env))

    def test_empty_allowlist_and_garbage_deliver_nothing(self):
        self.assertFalse(email_allowed('yo@dominio.es', STAGING))
        self.assertFalse(email_allowed('sin-arroba', {**STAGING, 'STAGING_EMAIL_ALLOWLIST': 'sin-arroba'}))
        self.assertFalse(email_allowed(None, {**STAGING, 'STAGING_EMAIL_ALLOWLIST': '@x.es'}))

    def test_send_mail_does_not_touch_smtp_for_a_blocked_recipient(self):
        from helpers import EmailController
        env = {'STAGING_MODE': '1', 'STAGING_EMAIL_ALLOWLIST': 'yo@dominio.es'}
        with mock.patch.dict(os.environ, env), mock.patch.object(EmailController.smtplib, 'SMTP', side_effect=AssertionError('SMTP usado')):
            sent = EmailController.send_mail('from@x.es', 'u', 'p', 'smtp.example', 587, 'cliente@real.es', 's', 'x.es', 'hola', 'plain')
        self.assertTrue(sent, 'se da por enviado: no debe reintentarse')

    def test_send_mail_delivers_to_the_allowlist(self):
        from helpers import EmailController
        # EMAIL_TEST_MODE lo deja puesto cualquier test que construya la app: se fuerza apagado para no depender del orden.
        env = {'STAGING_MODE': '1', 'STAGING_EMAIL_ALLOWLIST': 'yo@dominio.es', 'EMAIL_TEST_MODE': 'False'}
        smtp = mock.MagicMock()
        with mock.patch.dict(os.environ, env), mock.patch.object(EmailController, 'DEBUG', False),                 mock.patch.object(EmailController.smtplib, 'SMTP', return_value=smtp):
            sent = EmailController.send_mail('from@x.es', 'u', 'p', 'smtp.example', 587, 'yo@dominio.es', 's', 'x.es', 'hola', 'plain')
        self.assertTrue(sent)
        smtp.sendmail.assert_called_once()


SOURCE_ENV = """# comentario
SECRET_KEY=abc123
CRYPTO_KEY=ZZZ=
DATABASE_NAME=booking
DATABASE_USER=booking
DATABASE_PASS=PROD_DB_PASSWORD
DATABASE_HOST=booking-api.es
DATABASE_PORT=3307
REDIS_HOST=booking-api.es
REDIS_PASSWORD=PROD_REDIS_PASSWORD
CELERY_BROKER_URL=redis://:PROD_REDIS_PASSWORD@booking-api.es:6379/0
WAREHOUSE_DATABASE_URI=mysql+pymysql://booking:PROD_DB_PASSWORD@booking-api.es/booking_dw
HOST_BACKUP_API=https://backup.example
USERNAME_BACKUP_API=u
REMINDER_ENABLED=True
PURGE_ENABLED=True
TRUSTED_PROXIES=1
SSL_CERT_PATH=/x
LOG_LEVEL=INFO
EXPIRE_TOKEN_TIME=30 # minutes
"""


def parse_env(text):
    values = {}
    for line in text.splitlines():
        if '=' in line and not line.startswith('#'):
            key, value = line.split('=', 1)
            values[key] = value
    return values


class TestEnvBuilder(unittest.TestCase):

    def setUp(self):
        self.app_text, self.db_text = staging_env.build(SOURCE_ENV, allow_emails='yo@dominio.es', port=5003)
        self.app = parse_env(self.app_text)

    def test_nothing_of_production_infrastructure_survives(self):
        for secret in ('PROD_DB_PASSWORD', 'PROD_REDIS_PASSWORD', 'booking-api.es', 'backup.example'):
            self.assertNotIn(secret, self.app_text)
            self.assertNotIn(secret, self.db_text)
        for key in ('USERNAME_BACKUP_API', 'HOST_BACKUP_API', 'SSL_CERT_PATH'):
            self.assertNotIn(key, self.app)

    def test_keys_and_settings_are_inherited(self):
        self.assertEqual(self.app['SECRET_KEY'], 'abc123')
        self.assertEqual(self.app['CRYPTO_KEY'], 'ZZZ=')  # descifra los SMTP restaurados
        self.assertEqual(self.app['LOG_LEVEL'], 'INFO')
        self.assertIn('EXPIRE_TOKEN_TIME=30 # minutes', self.app_text)

    def test_staging_values_and_safe_switches(self):
        self.assertEqual(self.app['STAGING_MODE'], '1')
        self.assertEqual(self.app['STAGING_EMAIL_ALLOWLIST'], 'yo@dominio.es')
        self.assertEqual(self.app['STAGING_PORT'], '5003')
        self.assertEqual(self.app['REMINDER_ENABLED'], 'False')
        self.assertEqual(self.app['PURGE_ENABLED'], 'False')
        self.assertEqual(self.app['DATABASE_NAME'], 'booking')  # el nombre de la BD del dump
        self.assertEqual(staging_env.build(SOURCE_ENV, reminders=True)[0].count('REMINDER_ENABLED=True'), 1)

    def test_the_generated_file_passes_the_isolation_guard(self):
        values = dict(self.app, HOST_BACKUP_API=self.app.get('HOST_BACKUP_API'))
        self.assertEqual(isolation_problems(values, {'STAGING_MODE': '1'}), [])
        for key in ('DATABASE_URI', 'CELERY_BROKER_URL', 'WAREHOUSE_DATABASE_URI'):
            if key in values:
                self.assertEqual(isolation_problems({key: values[key]}, STAGING), [])

    def test_passwords_are_new_random_and_the_db_file_matches(self):
        db = parse_env(self.db_text)
        self.assertEqual(db['MYSQL_PASSWORD'], self.app['DATABASE_PASS'])
        self.assertEqual(db['MYSQL_DATABASE'], self.app['DATABASE_NAME'])
        self.assertNotIn(db['MYSQL_ROOT_PASSWORD'], self.app_text, 'la contraseña root no debe estar en el fichero que ven los contenedores de la app')
        other = parse_env(staging_env.build(SOURCE_ENV)[0])
        self.assertNotEqual(other['DATABASE_PASS'], self.app['DATABASE_PASS'])


class TestMigrationOrder(unittest.TestCase):

    def order(self):
        lines = (ROOT / 'docs/migrations/order.txt').read_text(encoding='utf-8').splitlines()
        return [line.strip() for line in lines if line.strip() and not line.startswith('#')]

    def test_every_sql_file_is_listed_once_and_exists(self):
        listed = self.order()
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(set(listed), {p.name for p in (ROOT / 'docs/migrations').glob('*.sql')},
                         'añade el .sql nuevo a docs/migrations/order.txt (en el orden en que se aplica)')

    def test_dependencies_come_first(self):
        order = self.order()
        before = [('reminders-M2-client.sql', 'reminders-M3-booking.sql'), ('reminders-M1-local-reminder-settings.sql', 'reminders-M4-reminder-tables.sql'),
                  ('reminders-M2-client.sql', 'reminders-M4-reminder-tables.sql'), ('reminders-M3-booking.sql', 'reminders-M4-reminder-tables.sql'),
                  ('warehouse-M2-booking-indexes.sql', 'warehouse-M1-schema.sql')]
        for first, second in before:
            self.assertLess(order.index(first), order.index(second), f'{first} va antes que {second}')


class TestComposeAndScripts(unittest.TestCase):

    def setUp(self):
        self.compose = yaml.safe_load((ROOT / 'docker/docker-compose.staging.yml').read_text(encoding='utf-8'))
        self.services = self.compose['services']

    def test_only_the_api_publishes_a_port(self):
        published = {name: svc['ports'] for name, svc in self.services.items() if 'ports' in svc}
        self.assertEqual(list(published), ['web'])
        self.assertTrue(published['web'][0].endswith(':5000'))

    def test_every_app_container_gets_the_staging_env_over_dot_env_and_staging_mode(self):
        for name, svc in self.services.items():
            if name in ('database', 'redis'):
                continue
            with self.subTest(service=name):
                self.assertIn('./.env.staging:/app/.env:ro', svc['volumes'])
                self.assertIn('STAGING_MODE=1', svc['environment'])
                self.assertIn('booking-api.es:127.0.0.1', svc['extra_hosts'])
                self.assertIn('/app/private:size=256m', svc['tmpfs'])
                self.assertNotIn('./.env', svc['volumes'])

    def test_database_credentials_are_not_in_the_app_env_file(self):
        self.assertEqual(self.services['database']['env_file'], ['./.env.staging.db'])
        self.assertNotIn('env_file', self.services['web'])

    def test_no_volume_or_network_is_shared_with_the_real_stack(self):
        self.assertEqual(set(self.compose['volumes']), {'staging-db', 'staging-redis', 'staging-public'})
        self.assertNotIn('networks', self.compose)

    def test_it_runs_the_same_services_as_production(self):
        prod = yaml.safe_load((ROOT / 'docker/docker-compose.prod.yml').read_text(encoding='utf-8'))['services']
        expected = {name for name in prod if name not in ('autoheal', 'backup', 'restore-db')}
        self.assertEqual(set(self.services), expected)

    def test_the_api_is_only_published_on_loopback_by_default(self):
        self.assertIn('${STAGING_BIND:-127.0.0.1}', self.services['web']['ports'][0])
        self.assertEqual(parse_env(staging_env.build(SOURCE_ENV)[0])['STAGING_BIND'], '127.0.0.1')
        self.assertEqual(parse_env(staging_env.build(SOURCE_ENV)[0])['TRUSTED_PROXIES'], '1')

    def test_the_apache_virtualhost_is_rendered_for_the_staging_name_only(self):
        bash = shutil.which('bash')
        if not bash:
            self.skipTest('sin bash')
        result = subprocess.run([bash, str(ROOT / 'scripts/staging_apache.sh'), 'render', '--port', '5009'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn('ServerName booking-api-test.local', out)
        self.assertNotIn('ServerName booking-api.ddns.net', out)
        self.assertIn('ProxyPass / http://127.0.0.1:5009/', out)
        self.assertIn('SSLEngine on', out)
        self.assertIn('Redirect permanent / https://booking-api-test.local/', out)
        self.assertNotIn('@', out.replace('${APACHE_LOG_DIR}', ''), 'queda un marcador sin sustituir')
        self.assertIn('${APACHE_LOG_DIR}', out, 'Apache debe expandirlo, no el shell')

    def test_the_apache_script_only_touches_its_own_files(self):
        text = (ROOT / 'scripts/staging_apache.sh').read_text(encoding='utf-8')
        self.assertIn('apache2ctl configtest', text)
        self.assertNotIn('a2enmod', text.replace('(actívalo tú: a2enmod', ''))  # no activa módulos
        self.assertNotIn('booking-api.conf', text)
        self.assertNotIn('sites-enabled/*', text)

    def test_shell_scripts_parse(self):
        bash = shutil.which('bash')
        if not bash:
            self.skipTest('sin bash')
        for script in ('staging.sh', 'promote-secondary.sh', 'staging_apache.sh'):
            result = subprocess.run([bash, '-n', str(ROOT / 'scripts' / script)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_script_refuses_to_run_on_the_primary_and_never_touches_the_primary_ports(self):
        text = (ROOT / 'scripts/staging.sh').read_text(encoding='utf-8')
        # El secundario también tiene docker-database-1 (comprobado en el servidor real): no puede ser la señal de "esto es el primario".
        self.assertIn('docker-backup-1', text)
        self.assertNotIn("grep -qx 'docker-database-1'", text)
        self.assertNotIn('3307', text)


if __name__ == '__main__':
    unittest.main()
