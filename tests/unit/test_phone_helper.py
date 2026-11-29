"""Normalización de teléfonos (F1.3): formatos, prefijos, inválidos y que el resultado sirve de clave de cliente."""
import unittest

from helpers.PhoneHelper import normalize_phone


class TestSpanishMobiles(unittest.TestCase):

    def test_national_mobile_gets_the_spanish_prefix(self):
        self.assertEqual(normalize_phone('600000000'), '34600000000')
        self.assertEqual(normalize_phone('712345678'), '34712345678')

    def test_every_common_way_of_writing_the_same_number_gives_the_same_key(self):
        forms = ['600000000', '600 000 000', '600-00-00-00', '600.000.000', '+34600000000', '+34 600 000 000',
                 '0034600000000', '0034 600 000 000', '34600000000', '+34 (600) 00 00 00', '  600000000  ']

        self.assertEqual({normalize_phone(f) for f in forms}, {'34600000000'})

    def test_accepts_non_string_input(self):
        self.assertEqual(normalize_phone(600000000), '34600000000')


class TestInternationalNumbers(unittest.TestCase):

    def test_other_countries_are_kept_with_their_prefix(self):
        self.assertEqual(normalize_phone('+44 7911 123456'), '447911123456')
        self.assertEqual(normalize_phone('0033612345678'), '33612345678')

    def test_international_length_limits(self):
        self.assertIsNone(normalize_phone('+1234567'))  # 7 dígitos
        self.assertEqual(normalize_phone('+12345678'), '12345678')  # 8
        self.assertEqual(normalize_phone('+123456789012345'), '123456789012345')  # 15
        self.assertIsNone(normalize_phone('+1234567890123456'))  # 16

    def test_international_number_cannot_start_with_zero(self):
        self.assertIsNone(normalize_phone('+0123456789'))

    def test_a_spanish_landline_is_not_usable_even_with_the_prefix(self):
        self.assertIsNone(normalize_phone('+34 912 345 678'))
        self.assertIsNone(normalize_phone('0034912345678'))


class TestInvalid(unittest.TestCase):

    def test_empty_values(self):
        for value in (None, '', '   ', '+', '00'):
            self.assertIsNone(normalize_phone(value), repr(value))

    def test_national_landlines_and_short_numbers(self):
        for value in ('912345678', '812345678', '60000000', '6000000000', '123'):
            self.assertIsNone(normalize_phone(value), value)

    def test_letters_and_symbols(self):
        for value in ('600 000 00x', 'abc', '600/000/000', '+34 600 000 000 ext 5', '6００000000'):
            self.assertIsNone(normalize_phone(value), value)

    def test_plus_only_counts_at_the_start(self):
        self.assertIsNone(normalize_phone('600+000000'))

    def test_result_fits_the_client_column(self):
        self.assertLessEqual(len(normalize_phone('+123456789012345')), 20)
