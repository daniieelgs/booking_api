"""Valores por defecto de los compose: un despliegue sin variables nunca arranca la API en modo debug."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestRuntimeDefaults(unittest.TestCase):

    def test_compose_files_default_to_debug_off(self):
        for name in ('docker-compose.yml', 'docker-compose.prod.yml'):
            with open(os.path.join(ROOT, 'docker', name), encoding='utf-8') as handle:
                defaults = re.findall(r'FLASK_DEBUG=\$\{FLASK_DEBUG:-(\w*)\}', handle.read())
            self.assertEqual(defaults, ['0'], name)


if __name__ == '__main__':
    unittest.main()
