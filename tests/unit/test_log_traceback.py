"""globals.log: el log de un error lleva el traceback completo, con su cadena de causas y redactado (#227)."""
import contextlib
import io
import logging
import unittest
from unittest import mock

import globals as app_globals

EMAIL = 'juan.perez@example.com'


class _SyncThread:
    def __init__(self, target=None, args=(), **_):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


def _inner():
    raise KeyError('clave interna')


def _outer():
    try:
        _inner()
    except KeyError as e:
        raise RuntimeError(f'fallo de negocio para {EMAIL}') from e


class TestLogTraceback(unittest.TestCase):

    def setUp(self):
        self.stream = io.StringIO()
        self.logger = logging.getLogger('test_log_traceback')
        self.logger.setLevel(logging.DEBUG)
        self.logger.handlers = [logging.StreamHandler(self.stream)]
        self.logger.propagate = False
        previous = app_globals.logger
        app_globals.setLogger(self.logger)
        self.addCleanup(setattr, app_globals, 'logger', previous)

    def _log(self, *args, **kwargs):
        with mock.patch.object(app_globals.threading, 'Thread', _SyncThread), contextlib.redirect_stdout(io.StringIO()):
            app_globals.log(*args, **kwargs)
        return self.stream.getvalue()

    def _caught(self):
        try:
            _outer()
        except Exception as e:
            return e

    def test_error_log_has_the_full_traceback_with_its_cause_chain(self):
        written = self._log('Algo fallo', level='ERROR', uuid='u1', error=self._caught(), save_cache=True)
        self.assertIn('Traceback (most recent call last)', written)
        self.assertIn('KeyError: \'clave interna\'', written)
        self.assertIn('The above exception was the direct cause of the following exception', written)
        self.assertIn('RuntimeError', written)
        # las líneas de código de los dos puntos donde falló
        self.assertIn('_inner()', written)
        self.assertIn("raise KeyError('clave interna')", written)
        self.assertIn('in _outer', written)

    def test_error_log_does_not_write_the_logger_thread_stack(self):
        written = self._log('Algo fallo', level='ERROR', uuid='u2', error=self._caught(), save_cache=True)
        self.assertNotIn('NoneType: None', written)
        self.assertNotIn('log_parallel', written)
        self.assertNotIn('threading.py', written)

    def test_traceback_is_redacted(self):
        written = self._log('Algo fallo', level='ERROR', uuid='u3', error=self._caught(), save_cache=True)
        self.assertNotIn(EMAIL, written)
        self.assertIn('j***@example.com', written)

    def test_warning_with_an_exception_also_gets_the_traceback(self):
        written = self._log('Reintento', level='WARNING', uuid='u4', error=self._caught(), save_cache=True)
        self.assertIn('Traceback (most recent call last)', written)

    def test_deep_recursion_keeps_every_frame_accounted_for(self):
        # Python compacta los frames idénticos consecutivos ("[Previous line repeated N more times]"): no se pierde ninguno
        def recurse(n):
            if n == 0:
                raise ValueError('fondo')
            recurse(n - 1)
        try:
            recurse(40)
        except ValueError as e:
            written = self._log('Profundo', level='ERROR', uuid='u5', error=e, save_cache=True)
        self.assertIn("ValueError: fondo", written)
        shown = written.count('recurse(n - 1)')
        repeated = int(written.split('[Previous line repeated ')[1].split(' more')[0])
        self.assertEqual(shown + repeated, 40)

    def test_error_that_is_not_an_exception_is_still_logged(self):
        written = self._log('Algo fallo', level='ERROR', uuid='u6', error=f'texto con {EMAIL}', save_cache=True)
        self.assertIn('texto con j***@example.com', written)
        self.assertNotIn('Traceback', written)

    def test_info_level_never_writes_a_traceback(self):
        written = self._log('Todo bien', level='INFO', uuid='u7', error=self._caught(), save_cache=True)
        self.assertNotIn('Traceback', written)


if __name__ == '__main__':
    unittest.main()
