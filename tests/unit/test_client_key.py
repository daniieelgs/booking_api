"""`client_key` (#219): cálculo seudónimo por local, clave maestra cifrada en la BD, rotación y que no se filtre nada."""
import base64
import contextlib
import hashlib
import hmac
import importlib.util
import io
import os
import re
import threading
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from db import db
from helpers import ClientKey as ck
from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException
from helpers.error.ClientKeyError.KekMissingException import KekMissingException
from helpers.error.ClientKeyError.KeyDecryptionException import KeyDecryptionException
from helpers.error.ClientKeyError.KeyNotInitializedException import KeyNotInitializedException
from helpers.error.ClientKeyError.KeyVersionExistsException import KeyVersionExistsException
from models.client_key_secret import ClientKeySecretModel
from tests.unit.db_support import DbTestCase
from tests.unit.log_support import capture_logs
from tests.unit.test_reminder_schema import created_tables, strip_comments

ROOT = Path(__file__).resolve().parents[2]
A, B = 'a' * 32, 'b' * 32
PHONE, OTHER_PHONE = '34600000001', '34600000002'
KEK = base64.b64encode(bytes(range(32))).decode()
OTHER_KEK = base64.b64encode(bytes(range(1, 33))).decode()


def load_script():
    spec = importlib.util.spec_from_file_location('client_key_script', ROOT / 'scripts' / 'client_key.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class KeyTestCase(DbTestCase):

    def setUp(self):
        patcher = mock.patch('globals.CLIENT_KEY_KEK', KEK)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def with_kek(self, value):
        return mock.patch('globals.CLIENT_KEY_KEK', value)


class TestKek(KeyTestCase):

    def test_a_generated_kek_is_32_random_bytes_in_base64(self):
        first, second = ck.generate_kek(), ck.generate_kek()

        self.assertEqual(len(base64.b64decode(first, validate=True)), 32)
        self.assertNotEqual(first, second)

    def test_a_missing_or_malformed_kek_is_rejected_before_anything_is_written(self):
        for bad in ('', '   ', 'no es base64!!', base64.b64encode(b'corta').decode(), base64.b64encode(bytes(33)).decode()):
            with self.with_kek(bad):
                with self.assertRaises(KekMissingException, msg=repr(bad)):
                    ck.create_master_key()
        self.assertEqual(ClientKeySecretModel.query.count(), 0)

    def test_the_kek_is_never_in_an_error_message(self):
        with self.with_kek(base64.b64encode(b'corta').decode()):
            with self.assertRaises(KekMissingException) as caught:
                ck.load_keyring()

        self.assertNotIn('corta', str(caught.exception))


class TestWrapping(KeyTestCase):
    kek = bytes(range(32))

    def test_round_trip(self):
        master = os.urandom(32)

        blob = ck.wrap_master_key(master, 1, self.kek)

        self.assertEqual(len(blob), ck.WRAPPED_BYTES)
        self.assertEqual(ck.unwrap_master_key(blob, 1, self.kek), master)

    def test_the_key_is_not_in_the_blob_and_every_wrap_differs(self):
        master = os.urandom(32)

        first, second = ck.wrap_master_key(master, 1, self.kek), ck.wrap_master_key(master, 1, self.kek)

        self.assertNotIn(master, first)
        self.assertNotEqual(first, second)  # nonce aleatorio

    def test_the_wrong_kek_fails(self):
        blob = ck.wrap_master_key(os.urandom(32), 1, self.kek)

        with self.assertRaises(KeyDecryptionException):
            ck.unwrap_master_key(blob, 1, bytes(range(1, 33)))

    def test_a_tampered_blob_fails(self):
        blob = bytearray(ck.wrap_master_key(os.urandom(32), 1, self.kek))
        blob[20] ^= 0x01

        with self.assertRaises(KeyDecryptionException):
            ck.unwrap_master_key(bytes(blob), 1, self.kek)

    def test_a_row_cannot_be_swapped_for_another_version(self):
        blob = ck.wrap_master_key(os.urandom(32), 1, self.kek)

        with self.assertRaises(KeyDecryptionException):
            ck.unwrap_master_key(blob, 2, self.kek)

    def test_a_blob_of_the_wrong_size_fails(self):
        for blob in (b'', b'x' * 10, b'x' * 61):
            with self.assertRaises(KeyDecryptionException):
                ck.unwrap_master_key(blob, 1, self.kek)


class TestVersions(KeyTestCase):

    def test_there_is_no_active_version_at_first(self):
        self.assertIsNone(ck.active_version())
        with self.assertRaises(KeyNotInitializedException):
            ck.load_keyring()

    def test_versions_count_up_and_the_latest_is_active(self):
        self.assertEqual(ck.create_master_key(), 1)
        self.assertEqual(ck.create_master_key(), 2)

        self.assertEqual((ck.active_version(), [v.version for v in ck.versions()]), (2, [1, 2]))

    def test_the_database_never_holds_the_key_in_the_clear(self):
        ck.create_master_key()
        master = ck.load_keyring()._master

        row = ClientKeySecretModel.query.one()

        self.assertEqual(len(row.wrapped_key), 60)
        self.assertNotIn(master, bytes(row.wrapped_key))

    def test_the_table_has_no_nullable_column_and_no_client_data(self):
        columns = inspect(db.engine).get_columns('client_key_secret')

        self.assertEqual([c['name'] for c in columns if c['nullable'] and not c['primary_key']], [])
        self.assertFalse([c['name'] for c in columns if re.search(r'phone|tlf|mail|^client_', c['name'])])

    def test_two_processes_creating_the_same_version_do_not_overwrite_each_other(self):
        real, calls = ck.addAndCommit, {'n': 0}

        def racing(row, *a, **k):
            if calls['n'] == 0:  # otro proceso se adelanta y crea esa versión justo antes
                calls['n'] += 1
                real(ClientKeySecretModel(version=row.version, wrapped_key=ck.wrap_master_key(os.urandom(32), row.version, bytes(range(32)))))
            return real(row, *a, **k)

        with mock.patch.object(ck, 'addAndCommit', side_effect=racing):
            version = ck.create_master_key()

        self.assertEqual(version, 2)
        self.assertEqual([v.version for v in ck.versions()], [1, 2])

    def test_it_gives_up_after_a_few_collisions(self):
        with mock.patch.object(ck, 'addAndCommit', side_effect=IntegrityError('x', {}, Exception())):
            with self.assertRaises(RuntimeError):
                ck.create_master_key()

    def test_loading_with_the_wrong_kek_fails_clearly(self):
        ck.create_master_key()

        with self.with_kek(OTHER_KEK):
            with self.assertRaises(KeyDecryptionException):
                ck.load_keyring()

    def test_check_versions_reports_which_ones_open(self):
        ck.create_master_key()
        with self.with_kek(OTHER_KEK):
            ck.create_master_key()  # la versión 2 se cifra con otra KEK

        self.assertEqual(ck.check_versions(), {1: True, 2: False})

    def test_all_the_key_errors_share_a_base_class(self):
        for exc in (KekMissingException, KeyDecryptionException, KeyNotInitializedException):
            self.assertTrue(issubclass(exc, ClientKeyException))


class TestClientKey(KeyTestCase):

    def setUp(self):
        super().setUp()
        ck.create_master_key()
        self.ring = ck.load_keyring()

    def expected(self, master, local, phone):
        local_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=ck.HKDF_SALT, info=b'client-key|local|' + local.encode()).derive(master)
        return hmac.new(local_key, phone.encode(), hashlib.sha256).hexdigest()

    def test_it_is_hmac_sha256_of_the_phone_with_an_hkdf_key_per_local(self):
        master = bytes(range(100, 132))

        self.assertEqual(ck.ClientKeyring(7, master).client_key(A, PHONE), self.expected(master, A, PHONE))

    def test_it_is_64_hex_characters_and_deterministic(self):
        first = self.ring.client_key(A, PHONE)

        self.assertRegex(first, r'^[0-9a-f]{64}$')
        self.assertEqual(first, self.ring.client_key(A, PHONE))
        self.assertEqual(first, ck.load_keyring().client_key(A, PHONE))  # otra carga de la misma versión

    def test_the_phone_does_not_appear_in_the_key(self):
        self.assertNotIn(PHONE, self.ring.client_key(A, PHONE))

    def test_the_same_phone_in_two_locals_gives_different_keys(self):
        self.assertNotEqual(self.ring.client_key(A, PHONE), self.ring.client_key(B, PHONE))

    def test_two_phones_in_the_same_local_give_different_keys(self):
        self.assertNotEqual(self.ring.client_key(A, PHONE), self.ring.client_key(A, OTHER_PHONE))

    def test_another_master_key_gives_another_key(self):
        self.assertNotEqual(self.ring.client_key(A, PHONE), ck.ClientKeyring(9, os.urandom(32)).client_key(A, PHONE))

    def test_only_a_normalized_phone_is_accepted(self):
        for bad in (None, '', ' ', '+34600000001', '34 600 000 001', '3460000000a', '1234567', '1' * 16, 'ABCDEFGHIJ', '١٢٣٤٥٦٧٨٩٠', 34600000001):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.ring.client_key(A, bad)

    def test_a_local_is_required(self):
        for bad in (None, '', 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.ring.client_key(bad, PHONE)

    def test_the_keyring_does_not_expose_the_master_key(self):
        master = self.ring._master

        self.assertNotIn(master.hex(), repr(self.ring))
        self.assertNotIn(master.hex(), str(self.ring))
        self.assertFalse(hasattr(self.ring, '__dict__'))

    def test_it_is_safe_to_use_from_several_threads(self):
        results, errors = set(), []

        def work():
            try:
                for _ in range(20):
                    results.add(self.ring.client_key(A, PHONE))
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        self.assertEqual((errors, len(results)), ([], 1))


class TestRotation(KeyTestCase):

    def test_rotating_changes_every_key_and_the_old_version_still_loads(self):
        ck.create_master_key()
        old_ring = ck.load_keyring()
        old = old_ring.client_key(A, PHONE)
        ck.create_master_key()
        new_ring = ck.load_keyring()

        self.assertEqual((old_ring.version, new_ring.version), (1, 2))
        self.assertNotEqual(old, new_ring.client_key(A, PHONE))
        self.assertEqual(ck.load_keyring(1).client_key(A, PHONE), old)  # para recalcular lo que dependía de la antigua

    def test_retiring_removes_only_the_older_versions(self):
        for _ in range(3):
            ck.create_master_key()

        removed = ck.retire_versions_below(3)

        self.assertEqual((removed, [v.version for v in ck.versions()]), ([1, 2], [3]))

    def test_retiring_a_version_that_does_not_exist_removes_nothing(self):
        ck.create_master_key()
        ck.create_master_key()

        with self.assertRaises(KeyNotInitializedException):
            ck.retire_versions_below(9)

        self.assertEqual([v.version for v in ck.versions()], [1, 2])

    def test_retiring_below_the_first_version_changes_nothing(self):
        ck.create_master_key()

        self.assertEqual(ck.retire_versions_below(1), [])
        self.assertEqual(ClientKeySecretModel.query.count(), 1)


class TestNothingLeaks(KeyTestCase):

    def test_the_logs_carry_versions_but_never_a_key(self):
        with capture_logs() as logs:
            ck.create_master_key()
            ck.create_master_key()
            master = ck.load_keyring()._master
            ck.retire_versions_below(2)
            raw = logs.raw()
            created = logs.entries(event='client_key.created')
            retired = logs.entries(event='client_key.retired')

        self.assertEqual([e['data']['version'] for e in created], [1, 2])
        self.assertEqual(retired[0]['data'], {'versions': [1], 'kept_from': 2})
        self.assertNotIn(master.hex(), raw)
        self.assertNotIn(base64.b64encode(master).decode(), raw)
        self.assertNotIn(KEK, raw)

    def test_a_failure_does_not_put_the_kek_in_the_message(self):
        ck.create_master_key()
        with self.with_kek(OTHER_KEK):
            with self.assertRaises(KeyDecryptionException) as caught:
                ck.load_keyring()

        self.assertNotIn(OTHER_KEK, str(caught.exception))
        self.assertNotIn(KEK, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


class TestScript(KeyTestCase):

    def run_script(self, *argv):
        script = load_script()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('app.create_app', return_value=self.app), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_generate_kek_prints_a_valid_key_and_does_not_touch_the_database(self):
        code, out, _ = self.run_script('generate-kek')

        self.assertEqual(code, 0)
        self.assertEqual(len(base64.b64decode(out.strip(), validate=True)), 32)
        self.assertEqual(ClientKeySecretModel.query.count(), 0)

    def test_init_creates_the_first_version_once(self):
        self.assertEqual(self.run_script('init')[0], 0)
        code, out, _ = self.run_script('init')

        self.assertEqual(code, 2)
        self.assertIn('Ya hay', out)
        self.assertEqual(ClientKeySecretModel.query.count(), 1)

    def test_rotate_needs_an_initialized_key(self):
        self.assertEqual(self.run_script('rotate')[0], 2)
        self.run_script('init')

        code, out, _ = self.run_script('rotate')

        self.assertEqual((code, ck.active_version()), (0, 2))
        self.assertIn('versión 2', out)

    def test_status_shows_versions_and_never_a_key(self):
        self.run_script('init')
        master = ck.load_keyring()._master

        code, out, _ = self.run_script('status')

        self.assertEqual(code, 0)
        self.assertIn('versión 1 (vigente)', out)
        self.assertIn('se abre', out)
        self.assertNotIn(master.hex(), out)
        self.assertNotIn(KEK, out)

    def test_status_fails_with_a_wrong_kek(self):
        self.run_script('init')

        with self.with_kek(OTHER_KEK):
            code, out, _ = self.run_script('status')

        self.assertEqual(code, 1)
        self.assertIn('NO SE ABRE', out)

    def test_a_missing_kek_is_a_clean_error_not_a_traceback(self):
        with self.with_kek(''):
            code, out, _ = self.run_script('init')

        self.assertEqual(code, 1)
        self.assertIn('CLIENT_KEY_KEK', out)
        self.assertEqual(ClientKeySecretModel.query.count(), 0)

    def test_retire_needs_confirmation(self):
        self.run_script('init')
        self.run_script('rotate')

        self.assertEqual(self.run_script('retire', '--below', '2')[0], 2)
        self.assertEqual(ClientKeySecretModel.query.count(), 2)
        code, out, _ = self.run_script('retire', '--below', '2', '--yes')

        self.assertEqual((code, ClientKeySecretModel.query.count()), (0, 1))
        self.assertIn('1', out)


class TestVersionedDdl(KeyTestCase):

    def test_the_migration_matches_the_model_and_only_adds_the_table(self):
        sql = strip_comments((ROOT / 'docs' / 'migrations' / 'clientkey-M1-client-key-secret.sql').read_text(encoding='utf-8'))
        created = created_tables(sql)
        inspector = inspect(db.engine)

        self.assertEqual(set(created), {'client_key_secret'})
        columns, uniques, _keys, _checks = created['client_key_secret']
        self.assertEqual(columns, {c['name'] for c in inspector.get_columns('client_key_secret')})
        self.assertEqual(uniques, {u['name'] for u in inspector.get_unique_constraints('client_key_secret')})
        self.assertIn('wrapped_key VARBINARY(60) NOT NULL', sql)
        self.assertNotRegex(sql, r'(?im)^\s*(ALTER|DROP|UPDATE|DELETE)\b')

    def test_init_sql_declares_the_table(self):
        init = (ROOT / 'db' / 'init.sql').read_text(encoding='utf-8')

        self.assertIn('CREATE TABLE client_key_secret', init)
        self.assertIn('DROP TABLE IF EXISTS client_key_secret', init)
        self.assertIn('wrapped_key VARBINARY(60) NOT NULL', init)

    def test_the_kek_is_documented_in_the_env_example_and_has_no_value(self):
        example = (ROOT / '.env.example').read_text(encoding='utf-8')

        self.assertRegex(example, r'(?m)^#CLIENT_KEY_KEK=\s*$')


class TestRewrap(KeyTestCase):

    def test_changing_the_kek_keeps_every_key_working(self):
        ck.create_master_key()
        ck.create_master_key()
        before = {v: ck.load_keyring(v).client_key(A, PHONE) for v in (1, 2)}

        with self.with_kek(OTHER_KEK):
            done = ck.rewrap_all(KEK)
            after = {v: ck.load_keyring(v).client_key(A, PHONE) for v in (1, 2)}

        self.assertEqual((done, after), ([1, 2], before))
        with self.assertRaises(KeyDecryptionException):  # la KEK antigua ya no abre nada
            ck.load_keyring()

    def test_if_one_version_does_not_open_with_the_old_kek_nothing_changes(self):
        ck.create_master_key()
        with self.with_kek(OTHER_KEK):
            ck.create_master_key()  # la versión 2 ya estaba con otra KEK
        stored = {r.version: bytes(r.wrapped_key) for r in ck.versions()}

        with self.with_kek(base64.b64encode(bytes(range(2, 34))).decode()):
            with self.assertRaises(KeyDecryptionException):
                ck.rewrap_all(KEK)

        self.assertEqual({r.version: bytes(r.wrapped_key) for r in ck.versions()}, stored)

    def test_a_wrong_old_kek_changes_nothing(self):
        ck.create_master_key()
        stored = bytes(ck.versions()[0].wrapped_key)

        with self.with_kek(OTHER_KEK):
            with self.assertRaises(KeyDecryptionException):
                ck.rewrap_all(base64.b64encode(bytes(range(9, 41))).decode())
            with self.assertRaises(KekMissingException):
                ck.rewrap_all('')

        self.assertEqual(bytes(ck.versions()[0].wrapped_key), stored)

    def test_the_log_names_versions_and_no_key(self):
        ck.create_master_key()
        with capture_logs() as logs:
            with self.with_kek(OTHER_KEK):
                ck.rewrap_all(KEK)
            raw, events = logs.raw(), logs.entries(event='client_key.rewrapped')

        self.assertEqual(events[0]['data'], {'versions': [1]})
        self.assertNotIn(KEK, raw)
        self.assertNotIn(OTHER_KEK, raw)

    def test_the_script_reads_the_old_kek_from_the_environment(self):
        script = TestScript.run_script
        ck.create_master_key()

        with mock.patch.dict(os.environ, {'CLIENT_KEY_KEK_OLD': KEK}), self.with_kek(OTHER_KEK):
            code, out, _ = script(self, 'rewrap')

        self.assertEqual(code, 0)
        self.assertIn('Re-cifradas las versiones: 1', out)
        with self.with_kek(OTHER_KEK):
            self.assertEqual(ck.check_versions(), {1: True})

    def test_the_script_fails_cleanly_without_the_old_kek(self):
        ck.create_master_key()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CLIENT_KEY_KEK_OLD', None)
            code, out, _ = TestScript.run_script(self, 'rewrap')

        self.assertEqual(code, 1)
        self.assertIn('CLIENT_KEY_KEK', out)


class TestHardening(KeyTestCase):
    """Hallazgos de la revisión de seguridad de #219."""

    def test_init_with_an_explicit_version_never_creates_another_one_when_it_loses_the_race(self):
        real = ck.addAndCommit

        def racing(row, *a, **k):  # otro proceso crea la versión 1 justo antes
            real(ClientKeySecretModel(version=1, wrapped_key=ck.wrap_master_key(os.urandom(32), 1, bytes(range(32)))))
            return real(row, *a, **k)

        with mock.patch.object(ck, 'addAndCommit', side_effect=racing):
            with self.assertRaises(KeyVersionExistsException):
                ck.create_master_key(version=1)

        self.assertEqual([v.version for v in ck.versions()], [1])  # ninguna versión 2 que nadie pidió

    def test_the_script_reports_the_race_and_creates_nothing_more(self):
        real = ck.addAndCommit

        def racing(row, *a, **k):
            real(ClientKeySecretModel(version=1, wrapped_key=ck.wrap_master_key(os.urandom(32), 1, bytes(range(32)))))
            return real(row, *a, **k)

        with mock.patch.object(ck, 'addAndCommit', side_effect=racing):
            code, out, _ = TestScript.run_script(self, 'init')

        self.assertEqual(code, 2)
        self.assertIn('Otro proceso', out)
        self.assertEqual([v.version for v in ck.versions()], [1])

    def test_rotate_through_the_script_creates_exactly_the_next_version(self):
        ck.create_master_key()

        code, _, _ = TestScript.run_script(self, 'rotate')

        self.assertEqual((code, [v.version for v in ck.versions()]), (0, [1, 2]))

    def test_retire_does_not_delete_anything_if_the_version_kept_does_not_open(self):
        ck.create_master_key()
        with self.with_kek(OTHER_KEK):
            ck.create_master_key()  # la 2 está cifrada con otra KEK que ya no es la actual

        with self.assertRaises(KeyDecryptionException):
            ck.retire_versions_below(2)

        self.assertEqual([v.version for v in ck.versions()], [1, 2])

    def test_rewrap_locks_the_rows_it_rewrites(self):
        ck.create_master_key()
        seen = []
        real = ClientKeySecretModel.query.__class__.with_for_update

        def spy(query, *a, **k):
            seen.append(True)
            return real(query, *a, **k)

        with mock.patch.object(ClientKeySecretModel.query.__class__, 'with_for_update', spy), self.with_kek(OTHER_KEK):
            ck.rewrap_all(KEK)

        self.assertEqual(seen, [True])

    def test_rewrap_tells_the_operator_it_does_not_close_a_kek_leak(self):
        ck.create_master_key()

        with mock.patch.dict(os.environ, {'CLIENT_KEY_KEK_OLD': KEK}), self.with_kek(OTHER_KEK):
            _, out, _ = TestScript.run_script(self, 'rewrap')

        self.assertIn('no cambia la clave maestra', out)
        self.assertIn('rotate', out)

    def test_the_docs_state_the_threat_model_and_the_kek_leak_procedure(self):
        doc = (ROOT / 'docs' / 'client-key.md').read_text(encoding='utf-8')

        self.assertIn('No protege la BD operativa', doc)
        self.assertIn('además `rotate`', doc)
        self.assertIn('no** tiene `CLIENT_KEY_KEK`', doc)
