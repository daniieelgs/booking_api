"""Arranque del servidor web (#322): el secundario puede usar gunicorn con concurrencia fija; sin pedirlo, sigue `flask run`."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def read(*parts, encoding='utf-8'):
    with open(os.path.join(ROOT, *parts), encoding=encoding) as handle:
        return handle.read()


class TestWebServer(unittest.TestCase):

    def test_gunicorn_is_opt_in_bounded_and_without_control_socket(self):
        script = read('docker', 'docker-entrypoint.sh')
        self.assertIn('[ "${WEB_SERVER:-}" = "gunicorn" ]', script)
        command = re.search(r'exec gunicorn wsgi:application .*?(?=\nelse)', script, re.S).group(0)
        for option in ('--worker-class gthread', '--workers "${GUNICORN_WORKERS:-2}"', '--threads "${GUNICORN_THREADS:-8}"', '--backlog', '--worker-connections', '--no-control-socket'):
            self.assertIn(option, command)

    def test_the_development_compose_passes_the_choice_to_the_container(self):
        self.assertIn('- WEB_SERVER=${WEB_SERVER:-}\n', read('docker', 'docker-compose.yml'))

    def test_gunicorn_is_a_pinned_requirement(self):
        self.assertRegex(read('requirements.txt', encoding='utf-16'), r'(?m)^gunicorn==\d+\.\d+\.\d+$')


if __name__ == '__main__':
    unittest.main()
