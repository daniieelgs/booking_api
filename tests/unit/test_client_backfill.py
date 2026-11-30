"""Relleno de clientes (F1.3): idempotencia, `--dry-run`, normalización, frecuencia de uso por local, lotes y carreras.
BD de test (SQLite en memoria); la ejecución real contra MariaDB se documenta en la PR."""
import datetime
import importlib.util
from pathlib import Path
from unittest import mock

from sqlalchemy.exc import IntegrityError

from db import db
from helpers import ClientBackfill
from helpers.ClientBackfill import backfill_clients
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

NOW = datetime.datetime(2030, 6, 1, 10, 0)
A, B = 'a' * 32, 'b' * 32
NO_PAUSE = dict(pause_seconds=0)


class BackfillTestCase(DbTestCase):

    def seed(self):
        super().seed()
        self.workers = {}
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid',
                                      password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            worker = WorkerModel(name='W')
            db.session.add_all([group, worker])
            db.session.flush()
            db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
            self.workers[local_id] = worker.id
        db.session.commit()

    def booking(self, tlf, local_id=A, worker_id='auto', **extra):
        worker_id = self.workers[local_id] if worker_id == 'auto' else worker_id
        booking = BookingModel(datetime_init=datetime.datetime(2030, 6, 11, 12, 0),
                               datetime_end=datetime.datetime(2030, 6, 11, 13, 0), status_id=2, client_tlf=tlf,
                               worker_id=worker_id, datetime_created=NOW, datetime_updated=NOW, **extra)
        db.session.add(booking)
        db.session.commit()
        return booking.id

    def client_id_of(self, booking_id):
        db.session.expire_all()
        return db.session.get(BookingModel, booking_id).client_id

    def clients(self):
        return {(c.local_id, c.phone_norm) for c in ClientModel.query}


class TestBackfill(BackfillTestCase):

    def test_creates_one_client_per_phone_and_links_every_booking(self):
        first = self.booking('600 000 000')
        second = self.booking('+34600000000')
        other = self.booking('611111111')

        summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(self.clients(), {(A, '34600000000'), (A, '34611111111')})
        self.assertEqual(self.client_id_of(first), self.client_id_of(second))
        self.assertNotEqual(self.client_id_of(first), self.client_id_of(other))
        self.assertEqual((summary.scanned, summary.linked, summary.clients_created), (3, 3, 2))

    def test_the_same_phone_in_two_locals_is_two_clients(self):
        in_a = self.booking('600000000', A)
        in_b = self.booking('600000000', B)

        backfill_clients(**NO_PAUSE)

        self.assertEqual(self.clients(), {(A, '34600000000'), (B, '34600000000')})
        self.assertNotEqual(self.client_id_of(in_a), self.client_id_of(in_b))

    def test_a_second_run_changes_nothing(self):
        for tlf in ('600000000', '611111111', 'garbage'):
            self.booking(tlf)
        backfill_clients(**NO_PAUSE)
        snapshot = [(c.id, c.local_id, c.phone_norm, c.datetime_created) for c in ClientModel.query.order_by('id')]

        summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(snapshot, [(c.id, c.local_id, c.phone_norm, c.datetime_created)
                                    for c in ClientModel.query.order_by('id')])
        self.assertEqual((summary.linked, summary.clients_created), (0, 0))

    def test_reuses_an_existing_client(self):
        existing = ClientModel(local_id=A, phone_norm='34600000000', datetime_created=NOW)
        db.session.add(existing)
        db.session.commit()
        booking = self.booking('600000000')

        summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(self.client_id_of(booking), existing.id)
        self.assertEqual((ClientModel.query.count(), summary.clients_created), (1, 0))

    def test_does_not_change_bookings_that_already_have_a_client(self):
        mine = ClientModel(local_id=A, phone_norm='34699999999', datetime_created=NOW)
        db.session.add(mine)
        db.session.commit()
        booking = self.booking('600000000', client_id=mine.id)

        summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(self.client_id_of(booking), mine.id)
        self.assertEqual(summary.scanned, 0)

    def test_new_clients_are_stamped_in_utc(self):
        self.booking('600000000')
        before = datetime.datetime.utcnow()

        backfill_clients(**NO_PAUSE)

        created = ClientModel.query.one().datetime_created
        self.assertTrue(before - datetime.timedelta(seconds=1) <= created <= datetime.datetime.utcnow())

    def test_backfill_touches_nothing_but_clients_and_the_client_reference(self):
        booking = self.booking('600000000', client_name='Ana', client_email='ana@example.com')

        backfill_clients(**NO_PAUSE)

        db.session.expire_all()
        row = db.session.get(BookingModel, booking)
        self.assertEqual((row.client_name, row.client_email, row.client_tlf, row.datetime_updated),
                         ('Ana', 'ana@example.com', '600000000', NOW))


class TestSkippedBookings(BackfillTestCase):

    def test_invalid_and_missing_phones_are_counted_and_skipped_without_aborting(self):
        good = self.booking('600000000')
        landline = self.booking('912345678')
        garbage = self.booking('abc')
        empty = self.booking('  ')
        none = self.booking(None)

        summary = backfill_clients(**NO_PAUSE)

        self.assertIsNotNone(self.client_id_of(good))
        for skipped in (landline, garbage, empty, none):
            self.assertIsNone(self.client_id_of(skipped))
        self.assertEqual((summary.scanned, summary.linked, summary.invalid_phone, summary.no_phone), (5, 1, 2, 2))

    def test_a_booking_without_worker_has_no_local(self):
        orphan = self.booking('600000000', worker_id=None)

        summary = backfill_clients(**NO_PAUSE)

        self.assertIsNone(self.client_id_of(orphan))
        self.assertEqual((summary.no_local, ClientModel.query.count()), (1, 0))

    def test_a_worker_in_two_locals_is_ambiguous_and_skipped(self):
        group_b = WorkGroupModel.query.filter_by(local_id=B).one()
        db.session.add(WorkGroupWorkerModel(work_group_id=group_b.id, worker_id=self.workers[A]))
        db.session.commit()
        booking = self.booking('600000000', A)

        summary = backfill_clients(**NO_PAUSE)

        self.assertIsNone(self.client_id_of(booking))
        self.assertEqual(summary.no_local, 1)

    def test_a_worker_in_two_groups_of_the_same_local_is_fine(self):
        second_group = WorkGroupModel(name='G2', local_id=A)
        db.session.add(second_group)
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=second_group.id, worker_id=self.workers[A]))
        db.session.commit()
        booking = self.booking('600000000', A)

        backfill_clients(**NO_PAUSE)

        self.assertIsNotNone(self.client_id_of(booking))


class TestDryRun(BackfillTestCase):

    def test_dry_run_writes_nothing_and_reports_what_it_would_do(self):
        bookings = [self.booking('600000000'), self.booking('600 000 000'), self.booking('611111111'),
                    self.booking('abc')]

        summary = backfill_clients(dry_run=True, **NO_PAUSE)

        self.assertEqual(ClientModel.query.count(), 0)
        self.assertTrue(all(self.client_id_of(b) is None for b in bookings))
        self.assertEqual((summary.dry_run, summary.scanned, summary.linked, summary.clients_created,
                          summary.invalid_phone), (True, 4, 3, 2, 1))

    def test_dry_run_summary_matches_the_real_run(self):
        for tlf in ('600000000', '600000000', '611111111', 'abc', None):
            self.booking(tlf)
        self.booking('600000000', B)

        dry = backfill_clients(dry_run=True, batch_size=2, **NO_PAUSE)
        real = backfill_clients(batch_size=2, **NO_PAUSE)

        for field in ('scanned', 'linked', 'clients_created', 'no_phone', 'invalid_phone', 'no_local', 'batches'):
            self.assertEqual(getattr(dry, field), getattr(real, field), field)

    def test_dry_run_does_not_double_count_a_new_client_across_batches(self):
        for _ in range(5):
            self.booking('600000000')

        summary = backfill_clients(dry_run=True, batch_size=2, **NO_PAUSE)

        self.assertEqual((summary.clients_created, summary.linked, summary.batches), (1, 5, 3))


class TestBatchesAndPauses(BackfillTestCase):

    def test_processes_everything_in_bounded_batches(self):
        ids = [self.booking('6%08d' % i) for i in range(7)]

        summary = backfill_clients(batch_size=3, **NO_PAUSE)

        self.assertEqual((summary.batches, summary.linked, ClientModel.query.count()), (3, 7, 7))
        self.assertTrue(all(self.client_id_of(i) is not None for i in ids))

    def test_pauses_between_batches_but_not_after_the_last(self):
        for i in range(7):
            self.booking('6%08d' % i)
        sleeps = []

        backfill_clients(batch_size=3, pause_seconds=0.5, sleep=sleeps.append)

        self.assertEqual(sleeps, [0.5, 0.5])  # 3 + 3 (pausa) + 1 (último, parcial: sin pausa)

    def test_batches_are_committed_one_by_one_so_progress_survives_an_error(self):
        for i in range(6):
            self.booking('6%08d' % i)
        calls = []

        def boom(seconds):
            calls.append(seconds)
            if len(calls) == 1:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            backfill_clients(batch_size=3, pause_seconds=1, sleep=boom)

        self.assertEqual(ClientModel.query.count(), 3)  # el primer lote quedó guardado
        summary = backfill_clients(batch_size=3, **NO_PAUSE)
        self.assertEqual((ClientModel.query.count(), summary.linked), (6, 3))  # reanuda sin repetir

    def test_batch_size_must_be_positive(self):
        with self.assertRaises(ValueError):
            backfill_clients(batch_size=0)

    def test_local_filter_only_touches_that_local(self):
        in_a = self.booking('600000000', A)
        in_b = self.booking('611111111', B)

        summary = backfill_clients(local_id=B, **NO_PAUSE)

        self.assertIsNone(self.client_id_of(in_a))
        self.assertIsNotNone(self.client_id_of(in_b))
        self.assertEqual(summary.scanned, 1)


class TestConcurrentClientCreation(BackfillTestCase):

    def test_a_client_created_by_someone_else_in_the_middle_is_reused(self):
        booking = self.booking('600000000')
        real_add = ClientBackfill.addAndCommit
        raced = []

        def racing_add(*models, **kwargs):
            if not raced:  # otro proceso (F1.4) crea el cliente justo antes de nuestro insert
                raced.append(True)
                db.session.add(ClientModel(local_id=A, phone_norm='34600000000', datetime_created=NOW))
                db.session.commit()
            return real_add(*models, **kwargs)

        with mock.patch.object(ClientBackfill, 'addAndCommit', racing_add):
            summary = backfill_clients(**NO_PAUSE)

        self.assertEqual(ClientModel.query.count(), 1)
        self.assertEqual(self.client_id_of(booking), ClientModel.query.one().id)
        self.assertEqual(summary.clients_created, 0)

    def test_gives_up_loudly_if_the_clients_can_never_be_created(self):
        self.booking('600000000')

        with mock.patch.object(ClientBackfill, 'addAndCommit', side_effect=IntegrityError('x', {}, Exception())):
            with self.assertRaises(RuntimeError):
                backfill_clients(**NO_PAUSE)


class TestCommandLine(BackfillTestCase):

    @staticmethod
    def script():
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'backfill_clients.py'
        spec = importlib.util.spec_from_file_location('backfill_clients_script', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_defaults_are_gentle(self):
        args = self.script().parse_args([])

        self.assertEqual((args.dry_run, args.batch_size, args.pause, args.local), (False, 500, 0.2, None))

    def test_flags(self):
        args = self.script().parse_args(['--dry-run', '--batch-size', '50', '--pause', '1.5', '--local', A])

        self.assertEqual((args.dry_run, args.batch_size, args.pause, args.local), (True, 50, 1.5, A))

    def test_summary_text_says_when_nothing_was_written(self):
        script = self.script()

        dry = script.format_summary(ClientBackfill.BackfillSummary(dry_run=True, scanned=3, linked=2))
        real = script.format_summary(ClientBackfill.BackfillSummary(scanned=3, linked=2))

        self.assertIn('no se ha escrito nada', dry)
        self.assertIn('que se crearían', dry)
        self.assertNotIn('no se ha escrito nada', real)
