"""Fecha en español para los correos (#191): `longDateEs` y `relativeDayEs`."""
import datetime
import unittest

from helpers.DatetimeHelper import MONTHS_ES, WEEKDAYS_ES, longDateEs, relativeDayEs


class TestLongDateEs(unittest.TestCase):

    def test_weekday_day_and_month(self):
        self.assertEqual(longDateEs(datetime.date(2025, 7, 28)), 'lunes, 28 de julio')

    def test_accepts_a_datetime(self):
        self.assertEqual(longDateEs(datetime.datetime(2030, 1, 5, 16, 30)), 'sábado, 5 de enero')

    def test_day_has_no_leading_zero(self):
        self.assertEqual(longDateEs(datetime.date(2026, 3, 1)), 'domingo, 1 de marzo')

    def test_every_weekday_and_month_has_a_name(self):
        self.assertEqual(len(WEEKDAYS_ES), 7)
        self.assertEqual(len(MONTHS_ES), 12)
        names = {longDateEs(datetime.date(2026, month, 15)).split(' de ')[1] for month in range(1, 13)}
        self.assertEqual(names, set(MONTHS_ES))
        days = {longDateEs(datetime.date(2026, 6, day)).split(',')[0] for day in range(1, 8)}
        self.assertEqual(days, set(WEEKDAYS_ES))


class TestRelativeDayEs(unittest.TestCase):
    TODAY = datetime.date(2025, 7, 27)  # domingo

    def test_same_day_is_today(self):
        self.assertEqual(relativeDayEs(datetime.date(2025, 7, 27), self.TODAY), 'hoy')

    def test_next_day_is_tomorrow(self):
        self.assertEqual(relativeDayEs(datetime.date(2025, 7, 28), self.TODAY), 'mañana')

    def test_tomorrow_across_a_month_end(self):
        self.assertEqual(relativeDayEs(datetime.date(2025, 8, 1), datetime.date(2025, 7, 31)), 'mañana')

    def test_two_days_or_more_uses_the_weekday(self):
        self.assertEqual(relativeDayEs(datetime.date(2025, 7, 29), self.TODAY), 'el martes')
        self.assertEqual(relativeDayEs(datetime.date(2025, 8, 2), self.TODAY), 'el sábado')

    def test_a_past_day_uses_the_weekday_too(self):
        self.assertEqual(relativeDayEs(datetime.date(2025, 7, 26), self.TODAY), 'el sábado')


if __name__ == '__main__':
    unittest.main()
