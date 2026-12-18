import unittest

from marshmallow import ValidationError

from schema import LocalSettingsPatchSchema


class TestPrivacyPageUrl(unittest.TestCase):
    """#297: la página de privacidad de cada local es https y sin fragmento (el backend añade `#kind=...&token=...`)."""

    def load(self, **data):
        return LocalSettingsPatchSchema(partial=True).load(data)

    def test_valid_https_urls_and_null_are_accepted(self):
        loaded = self.load(privacy_access_url='https://www.sublime.test/privacidad/mis-datos', privacy_erasure_url=None)

        self.assertEqual(loaded['privacy_access_url'], 'https://www.sublime.test/privacidad/mis-datos')
        self.assertIsNone(loaded['privacy_erasure_url'])

    def test_http_fragment_and_garbage_are_rejected(self):
        for value in ('http://www.sublime.test/privacidad', 'https://www.sublime.test/privacidad#kind=access', 'no-es-una-url', 'javascript:alert(1)', ''):
            with self.subTest(value=value), self.assertRaises(ValidationError) as ctx:
                self.load(privacy_erasure_url=value)
            self.assertIn('privacy_erasure_url', ctx.exception.messages)


if __name__ == '__main__':
    unittest.main()
