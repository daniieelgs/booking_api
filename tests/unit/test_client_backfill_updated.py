"""El relleno de clientes no puede cambiar `booking.datetime_updated` (#169): en la BD real un trigger lo reescribe con `NOW()` en cada
`UPDATE` de una reserva, y se conserva con `SET STATEMENT timestamp=...`. Aquí, sin MariaDB: la época que se fija, el SQL que se emite, la
verificación previa al `COMMIT` que revierte el lote si algo cambiase y el resumen. La prueba con el trigger real está en
`tests/integration/services/test_backfill_preserves_updated.py`."""
import datetime
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from db import db
from helpers import ClientBackfill as cb
from helpers.ClientBackfill import BackfillSummary, backfill_clients
from models.booking import BookingModel
from tests.unit.test_client_backfill import A, NO_PAUSE, BackfillTestCase


class TestEpoch(BackfillTestCase):

    def test_now_returns_the_same_wall_clock_in_summer_winter_and_the_ambiguous_hour(self):
        import pytz
        madrid = pytz.timezone('Europe/Madrid')
        for moment in (datetime.datetime(2026, 7, 15, 18, 30, 5), datetime.datetime(2026, 1, 9, 9, 39, 40),
                       datetime.datetime(2025, 10, 26, 2, 30, 0), datetime.datetime(2026, 3, 29, 3, 15, 0)):
            shown = datetime.datetime.fromtimestamp(cb._epoch(moment), madrid).replace(tzinfo=None)

            self.assertEqual(shown, moment)

    def test_the_server_zone_comes_from_the_configuration(self):
        moment = datetime.datetime(2026, 7, 15, 12, 0, 0)

        with mock.patch('globals.DATABASE_TIMEZONE', 'UTC'):
            utc = cb._epoch(moment)
        self.assertEqual(cb._epoch(moment) - utc, -7200)  # Madrid en verano va 2 h por delante de UTC


class TestMariaDbStatement(BackfillTestCase):
    """Con MariaDB, cada grupo de reservas con el mismo `datetime_updated` va en un `UPDATE` con `SET STATEMENT timestamp=...`."""

    def link(self, rows, client_id=7):
        calls = []
        fake_db = SimpleNamespace(session=SimpleNamespace(
            execute=lambda statement, params: calls.append((str(statement), params)) or SimpleNamespace(rowcount=len(params['ids']))))
        summary = BackfillSummary()
        with mock.patch.object(cb, '_is_mysql', return_value=True), mock.patch.object(cb, 'db', fake_db):
            linked = cb._link_bookings(client_id, rows, summary)
        return linked, calls, summary

    def test_one_statement_per_distinct_datetime_updated_with_its_epoch(self):
        first, second = datetime.datetime(2025, 3, 1, 10, 0, 0), datetime.datetime(2026, 7, 15, 18, 30, 5)

        linked, calls, summary = self.link([(1, first), (2, second), (3, first)])

        self.assertEqual((linked, len(calls), summary.updated_not_preserved), (3, 2, 0))
        by_epoch = {sql.split('timestamp=')[1].split(' ')[0]: params['ids'] for sql, params in calls}
        self.assertEqual(by_epoch, {str(cb._epoch(first)): [1, 3], str(cb._epoch(second)): [2]})

    def test_the_statement_only_sets_the_client_and_only_where_it_is_still_null(self):
        _, calls, _ = self.link([(1, datetime.datetime(2025, 3, 1, 10, 0, 0))], client_id=42)

        sql, params = calls[0]
        self.assertRegex(sql, r'^SET STATEMENT timestamp=\d+ FOR UPDATE booking SET client_id = :client WHERE id IN \(__\[POSTCOMPILE_ids\]\) AND client_id IS NULL$')
        self.assertEqual((params['client'], params['ids']), (42, [1]))
        self.assertNotIn('datetime_updated', sql)

    def test_a_booking_without_a_datetime_updated_cannot_be_preserved_and_is_counted(self):
        linked, calls, summary = self.link([(1, None), (2, None)])

        self.assertEqual((linked, summary.updated_not_preserved), (2, 2))
        self.assertNotIn('SET STATEMENT', calls[0][0])

    def test_outside_mariadb_it_is_a_plain_update(self):
        booking_id = self.booking('600000000')
        client = cb.ClientModel(local_id=A, phone_norm='34600000000', datetime_created=datetime.datetime(2030, 1, 1))
        db.session.add(client)
        db.session.commit()

        linked = cb._link_bookings(client.id, [(booking_id, None)], BackfillSummary())
        db.session.commit()

        self.assertEqual((linked, self.client_id_of(booking_id)), (1, client.id))


class TestVerificationBeforeCommit(BackfillTestCase):

    def test_if_the_update_changed_datetime_updated_the_batch_is_rolled_back_and_the_backfill_aborts(self):
        ids = [self.booking('600000000'), self.booking('611111111')]
        before = {i: db.session.get(BookingModel, i).datetime_updated for i in ids}
        real = cb._link_bookings

        def damaging(client_id, rows, summary):  # simula un trigger que reescribe datetime_updated
            linked = real(client_id, rows, summary)
            BookingModel.query.filter(BookingModel.id.in_([i for i, _ in rows])).update(
                {'datetime_updated': datetime.datetime(2030, 1, 1)}, synchronize_session=False)
            return linked

        with mock.patch.object(cb, '_link_bookings', damaging):
            with self.assertRaisesRegex(RuntimeError, 'datetime_updated de 2 reservas'):
                backfill_clients(**NO_PAUSE)

        self.assertEqual([self.client_id_of(i) for i in ids], [None, None])  # el lote entero se revirtió
        db.session.expire_all()
        self.assertEqual({i: db.session.get(BookingModel, i).datetime_updated for i in ids}, before)  # y la fecha dañada también se deshizo

    def test_a_clean_run_passes_the_verification(self):
        ids = [self.booking('600000000'), self.booking('611111111')]
        before = {i: db.session.get(BookingModel, i).datetime_updated for i in ids}

        summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(summary.linked, 2)
        db.session.expire_all()
        self.assertEqual({i: db.session.get(BookingModel, i).datetime_updated for i in ids}, before)

    def test_a_dry_run_does_not_verify_nor_write(self):
        self.booking('600000000')

        with mock.patch.object(cb, '_check_updated_untouched') as check:
            backfill_clients(dry_run=True, **NO_PAUSE)

        check.assert_not_called()


class TestSummaryLine(BackfillTestCase):

    @staticmethod
    def script():
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'backfill_clients.py'
        spec = importlib.util.spec_from_file_location('backfill_clients_script_updated', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_summary_says_how_many_modification_dates_could_not_be_kept(self):
        summary = BackfillSummary(updated_not_preserved=3)

        self.assertIn('fechas de modificación sin conservar: 3', self.script().format_summary(summary))
