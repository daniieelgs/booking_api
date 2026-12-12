"""scripts/purge.py (#215): pide --dry-run o --yes (nunca los dos) y formatea el resultado."""
import contextlib
import io
import unittest

from helpers.Purge import StepResult
from scripts import purge as script


class TestArguments(unittest.TestCase):

    def parse(self, argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return script.parse_args(argv)

    def test_requires_dry_run_or_yes(self):
        with self.assertRaises(SystemExit):
            self.parse([])

    def test_rejects_both_flags_together(self):
        with self.assertRaises(SystemExit):
            self.parse(['--dry-run', '--yes'])

    def test_accepts_one_flag_and_steps(self):
        args = self.parse(['--dry-run', '--step', 'tokens', '--step', 'logs'])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.step, ['tokens', 'logs'])

    def test_rejects_an_unknown_step(self):
        with self.assertRaises(SystemExit):
            self.parse(['--yes', '--step', 'nope'])


class TestFormat(unittest.TestCase):

    def test_dry_run_says_nothing_was_deleted(self):
        text = script.format_results([StepResult('tokens', found=3, seconds=0.5, note='2 sin caducidad')], True)
        self.assertIn('MODO PRUEBA', text)
        self.assertIn('3 se borrarían', text)
        self.assertIn('2 sin caducidad', text)

    def test_real_run_shows_deleted_of_found(self):
        self.assertIn('2 borrados de 3', script.format_results([StepResult('logs', found=3, deleted=2)], False))


class TestTokenExpiry(unittest.TestCase):

    def test_a_token_without_exp_has_no_expiry(self):
        from helpers.security import tokenExpiry
        self.assertIsNone(tokenExpiry({'jti': 'x'}))

    def test_exp_becomes_naive_utc(self):
        import datetime
        from helpers.security import tokenExpiry
        self.assertEqual(tokenExpiry({'exp': 1800000000}), datetime.datetime(2027, 1, 15, 8, 0))


if __name__ == '__main__':
    unittest.main()
