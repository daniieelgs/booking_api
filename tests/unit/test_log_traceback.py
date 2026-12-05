"""globals.log: el log de un error lleva el traceback completo, con su cadena de causas y redactado (#227, #216)."""
import unittest

import globals as app_globals
from tests.unit.log_support import capture_logs

EMAIL = 'juan.perez@example.com'


def _inner():
    raise KeyError('clave interna')


def _outer():
    try:
        _inner()
    except KeyError as e:
        raise RuntimeError(f'fallo de negocio para {EMAIL}') from e


def _caught():
    try:
        _outer()
    except Exception as e:
        return e


class TestLogTraceback(unittest.TestCase):

    def _error_entry(self, level='ERROR', error=None, uuid='u1'):
        with capture_logs() as logs:
            app_globals.log('Algo fallo', level=level, uuid=uuid, error=error if error is not None else _caught())
            return logs.entries()[0]

    def test_error_log_has_the_full_traceback_with_its_cause_chain(self):
        entry = self._error_entry()
        stack = entry['error']['stack']
        self.assertEqual(entry['error']['type'], 'RuntimeError')
        self.assertIn('Traceback (most recent call last)', stack)
        self.assertIn("KeyError: 'clave interna'", stack)
        self.assertIn('The above exception was the direct cause of the following exception', stack)
        self.assertIn('RuntimeError', stack)
        self.assertIn('_inner()', stack)
        self.assertIn("raise KeyError('clave interna')", stack)
        self.assertIn('in _outer', stack)

    def test_error_log_does_not_write_the_logger_thread_stack(self):
        stack = self._error_entry()['error']['stack']
        self.assertNotIn('NoneType: None', stack)
        self.assertNotIn('threading.py', stack)
        self.assertNotIn('QueueListener', stack)

    def test_traceback_and_error_message_are_redacted(self):
        entry = self._error_entry()
        self.assertNotIn(EMAIL, entry['error']['stack'])
        self.assertNotIn(EMAIL, entry['error']['message'])
        self.assertIn('j***@example.com', entry['error']['stack'])

    def test_warning_with_an_exception_also_gets_the_traceback(self):
        entry = self._error_entry(level='WARNING')
        self.assertIn('Traceback (most recent call last)', entry['error']['stack'])

    def test_deep_recursion_keeps_every_frame_accounted_for(self):
        # Python compacta los frames idénticos consecutivos ("[Previous line repeated N more times]"): no se pierde ninguno
        def recurse(n):
            if n == 0:
                raise ValueError('fondo')
            recurse(n - 1)
        try:
            recurse(40)
        except ValueError as e:
            stack = self._error_entry(error=e)['error']['stack']
        self.assertIn('ValueError: fondo', stack)
        shown = stack.count('recurse(n - 1)')
        repeated = int(stack.split('[Previous line repeated ')[1].split(' more')[0])
        self.assertEqual(shown + repeated, 40)

    def test_error_that_is_not_an_exception_is_still_logged(self):
        entry = self._error_entry(error=f'texto con {EMAIL}')
        self.assertNotIn('error', entry)  # sin excepción no hay traza: el texto va en data
        self.assertNotIn(EMAIL, str(entry))
        self.assertIn('j***@example.com', entry['data']['error'])

    def test_info_level_with_an_exception_is_logged_with_its_traceback_only_if_asked_as_error(self):
        # `error=` en un INFO también lo recoge el JSON: la decisión de qué nivel usar es del que llama
        entry = self._error_entry(level='INFO')
        self.assertEqual(entry['level'], 'INFO')
        self.assertIn('error', entry)

    def test_error_goes_to_error_log_and_info_does_not(self):
        with capture_logs() as logs:
            app_globals.log('Todo bien', uuid='u2')
            app_globals.log('Algo fallo', level='ERROR', uuid='u3', error=_caught())
            self.assertEqual([e['uuid'] for e in logs.entries('error')], ['u3'])
            self.assertEqual({e['uuid'] for e in logs.entries('app')}, {'u2', 'u3'})


if __name__ == '__main__':
    unittest.main()
