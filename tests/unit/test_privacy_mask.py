"""Ocultación parcial de correos y teléfonos del informe de acceso (#223): el número de asteriscos es siempre el mismo."""
import unittest

from helpers.PrivacyMask import MASK, mask_email, mask_phone


class TestMaskEmail(unittest.TestCase):

    def test_first_and_last_character_and_the_whole_domain(self):
        self.assertEqual(mask_email('maria@example.com'), f'm{MASK}a@example.com')

    def test_the_number_of_asterisks_does_not_depend_on_the_length(self):
        for local in ('abcd', 'abcdefgh', 'a' * 40):
            self.assertEqual(mask_email(f'{local}@x.com').count('*'), len(MASK), local)

    def test_a_short_name_only_shows_its_first_character(self):
        for local in ('a', 'ab', 'abc'):
            self.assertEqual(mask_email(f'{local}@x.com'), f'a{MASK}@x.com', local)

    def test_four_characters_already_show_the_last_one(self):
        self.assertEqual(mask_email('abcd@x.com'), f'a{MASK}d@x.com')

    def test_it_splits_on_the_last_at_sign(self):
        self.assertEqual(mask_email('a@b@x.com'), f'a{MASK}@x.com')

    def test_something_that_is_not_an_address_is_hidden_entirely(self):
        for raw in ('', None, 'sin-arroba', '@x.com'):
            self.assertEqual(mask_email(raw), MASK, raw)

    def test_spaces_around_are_ignored(self):
        self.assertEqual(mask_email('  maria@example.com '), f'm{MASK}a@example.com')


class TestMaskPhone(unittest.TestCase):

    def test_first_digit_and_last_two(self):
        self.assertEqual(mask_phone('600111222'), f'6{MASK}22')

    def test_any_way_of_writing_the_same_number_gives_the_same_result(self):
        for raw in ('600111222', '+34 600 111 222', '34600111222', '0034600111222', '600-111-222'):
            self.assertEqual(mask_phone(raw), f'6{MASK}22', raw)

    def test_a_foreign_number_shows_its_first_digit_and_last_two(self):
        self.assertEqual(mask_phone('+44 7911 123456'), f'4{MASK}56')

    def test_empty_is_none_and_something_tiny_is_hidden_entirely(self):
        self.assertIsNone(mask_phone(None))
        self.assertIsNone(mask_phone('  '))
        self.assertEqual(mask_phone('12'), MASK)

    def test_a_non_mobile_number_is_still_hidden(self):
        self.assertEqual(mask_phone('912345678'), f'9{MASK}78')
