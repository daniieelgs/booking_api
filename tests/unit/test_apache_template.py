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

    def test_the_http_vhost_only_redirects(self):
        http = re.search(r'<VirtualHost \*:80>(.*?)</VirtualHost>', self.template(), re.S).group(1)
        self.assertNotIn('DEFLATE', http)
