"""La plantilla de Apache del primario comprime las respuestas JSON (#308)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestApacheTemplate(unittest.TestCase):

    def template(self):
        with open(os.path.join(ROOT, 'apache-flask.conf.template'), encoding='utf-8') as handle:
            return handle.read()

    def https_vhost(self):
        match = re.search(r'<VirtualHost \*:443>(.*?)</VirtualHost>', self.template(), re.S)
        self.assertIsNotNone(match, 'no hay vhost 443')
        return match.group(1)

    def test_the_https_vhost_compresses_json(self):
        self.assertRegex(self.https_vhost(), r'(?m)^\s*AddOutputFilterByType\s+DEFLATE\s+application/json\s*$')

    def test_the_compression_is_guarded_by_the_module(self):
        block = re.search(r'<IfModule mod_deflate\.c>(.*?)</IfModule>', self.https_vhost(), re.S)
        self.assertIsNotNone(block)
        self.assertIn('application/json', block.group(1))

    def test_the_wsgi_daemon_has_a_bounded_queue_and_explicit_concurrency(self):
        line = re.search(r'(?m)^\s*WSGIDaemonProcess\s+booking-api\s+(.*)$', self.https_vhost()).group(1)
        for option, value in (('processes', 1), ('threads', 15), ('queue-timeout', 10), ('listen-backlog', 64)):
            self.assertIn(f'{option}={value}', line)

    def test_slow_clients_and_huge_bodies_are_bounded(self):
        vhost = self.https_vhost()
        self.assertRegex(vhost, r'(?m)^\s*Timeout\s+60\s*$')
        self.assertRegex(vhost, r'(?m)^\s*RequestReadTimeout\s+header=\S+\s+body=\S+')
        limit = int(re.search(r'(?m)^\s*LimitRequestBody\s+(\d+)\s*$', vhost).group(1))
        self.assertEqual(limit, 16 * 1024 * 1024)  # el mismo que MAX_UPLOAD_BYTES por defecto

    def test_the_errors_apache_generates_carry_cors_without_duplicating_the_app_headers(self):
        for header in ('Access-Control-Allow-Origin', 'Retry-After'):
            line = re.search(rf'(?m)^\s*Header always set {header} .*$', self.https_vhost()).group(0)
            self.assertIn("-z resp('Access-Control-Allow-Origin')", line)
            for status in ('503', '504'):
                self.assertIn(f"'{status}'", line)  # mod_wsgi usa 504 para lo que caduca en la cola
        # El de Allow-Origin va el último: la condición de los otros mira esa misma cabecera.
        self.assertTrue(re.findall(r'(?m)^\s*Header always set (\S+)', self.https_vhost())[-1] == 'Access-Control-Allow-Origin')

    def test_the_tunable_values_are_literals_so_an_old_entrypoint_still_builds_a_valid_config(self):
        configured = set(re.findall(r'\$\{(\w+)\}', self.template()))
        self.assertEqual(configured, {'SERVER_NAME', 'APACHE_LOG_DIR'})

    def test_the_http_vhost_only_redirects(self):
        http = re.search(r'<VirtualHost \*:80>(.*?)</VirtualHost>', self.template(), re.S).group(1)
        self.assertNotIn('DEFLATE', http)
