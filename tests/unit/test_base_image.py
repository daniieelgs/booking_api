"""La imagen base fija la distribución (#323): el mod_wsgi de Debian tiene que usar la misma versión de Python que la app."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestBaseImage(unittest.TestCase):

    def test_the_base_image_pins_python_and_the_debian_release(self):
        with open(os.path.join(ROOT, 'docker', 'Dockerfile.base'), encoding='utf-8') as handle:
            images = re.findall(r'(?m)^FROM\s+(\S+)', handle.read())
        self.assertEqual(images, ['python:3.11-slim-bookworm'])


if __name__ == '__main__':
    unittest.main()