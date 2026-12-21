"""Las lecturas de reservas no deben bloquear filas con FOR UPDATE (#194)."""
import ast
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import BookingController
from helpers.BookingController import getBookings

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestGetBookingsLocking(unittest.TestCase):

    def run_get_bookings(self, **kwargs):
        query = mock.MagicMock()
        query.filter.return_value = query
        query.options.return_value = query
        query.with_for_update.return_value = query
        query.all.return_value = []
        with mock.patch.object(BookingController, 'LocalModel') as local_model, \
                mock.patch.object(BookingController, 'getBookingsQuery', return_value=query), \
                mock.patch.object(BookingController, 'StatusModel'):
            local_model.query.get.return_value = SimpleNamespace(location='Europe/Madrid')
            result = getBookings('local-1', None, None, **kwargs)
        return query, result

    def test_locks_rows_by_default_because_creating_a_booking_checks_overlaps_with_it(self):
        query, _ = self.run_get_bookings()
        query.with_for_update.assert_called_once_with()

    def test_does_not_lock_when_lock_is_false(self):
        query, result = self.run_get_bookings(lock=False)
        query.with_for_update.assert_not_called()
        self.assertEqual(result, [])


class TestReadEndpointsDoNotLock(unittest.TestCase):
    """Los GET de dia, semana y mes (publicos y del backoffice) solo leen: deben llamar a getBookings con lock=False."""

    def calls(self):
        with open(os.path.join(ROOT, 'resources', 'booking.py'), encoding='utf-8') as handle:
            tree = ast.parse(handle.read())
        found = []
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for node in ast.walk(cls):
                if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'getBookings':
                    keywords = {k.arg: k.value for k in node.keywords}
                    found.append((cls.name, node.lineno, keywords.get('lock')))
        return found

    def test_there_are_six_read_calls(self):
        self.assertEqual(len(self.calls()), 6)

    def test_every_read_call_passes_lock_false(self):
        for name, line, value in self.calls():
            with self.subTest(handler=name, line=line):
                self.assertIsInstance(value, ast.Constant)
                self.assertIs(value.value, False)


if __name__ == '__main__':
    unittest.main()
