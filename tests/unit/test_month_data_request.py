"""Rango de fechas de los endpoints /month (sin BD): regresión del mes de diciembre."""
import datetime
import unittest
from types import SimpleNamespace

from helpers.DataController import getMonthDataRequest
from helpers.error.DataError.UnspecifedDateException import UnspecifedDateException


def month_range(date):
    return getMonthDataRequest(SimpleNamespace(args={'date': date}))


class TestGetMonthDataRequest(unittest.TestCase):

    def test_december_ends_on_31_december_of_the_same_year(self):
        init, end = month_range('2026-12-10')

        self.assertEqual(init, datetime.datetime(2026, 12, 1))
        self.assertEqual(end, datetime.datetime(2026, 12, 31, 23, 59, 59))

    def test_every_month_range_is_non_empty_and_stays_inside_the_month(self):
        for year in (2025, 2026, 2028):
            for month in range(1, 13):
                with self.subTest(year=year, month=month):
                    init, end = month_range(f'{year}-{month:02d}-15')

                    self.assertEqual(init, datetime.datetime(year, month, 1))
                    self.assertGreater(end, init)
                    self.assertEqual((end.year, end.month), (year, month))
                    # El día siguiente al fin ya es del mes siguiente.
                    self.assertNotEqual((end + datetime.timedelta(seconds=1)).month, month)

    def test_leap_february_has_29_days(self):
        self.assertEqual(month_range('2028-02-01')[1], datetime.datetime(2028, 2, 29, 23, 59, 59))

    def test_common_february_has_28_days(self):
        self.assertEqual(month_range('2026-02-01')[1], datetime.datetime(2026, 2, 28, 23, 59, 59))

    def test_missing_date_raises(self):
        with self.assertRaises(UnspecifedDateException):
            getMonthDataRequest(SimpleNamespace(args={}))

    def test_invalid_date_raises_value_error(self):
        with self.assertRaises(ValueError):
            month_range('no-es-una-fecha')
