"""Borrado de reservas antiguas (#220): `purge_bookings` sobre el modelo real y un almacén SQLite.

Qué se comprueba: el plazo (17 y 19 meses, y el de cada local, acotado a un rango), que no se borra nada sin copia verificada en el almacén, el dry-run, la cascada
a los hijos (con `PRAGMA foreign_keys = ON`), que la preferencia de recordatorios del cliente sobrevive, que los hechos siguen en el almacén y la idempotencia.
"""
import datetime
from unittest import mock

from sqlalchemy import select, text

import globals as g
from db import db
from helpers import Purge, WarehouseEtl
from helpers.WarehouseSchema import fact_booking
from models.booking import BookingModel
from models.booking_staff_creation import BookingStaffCreationModel
from models.client import ClientModel
from models.local_retention_settings import LocalRetentionSettingsModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.service_booking import ServiceBookingModel
from tests.unit.test_warehouse_etl import A, B, CANCELLED, CONFIRMED, DONE, EtlTestCase, T0

PURGE_NOW = datetime.datetime(2030, 6, 20, 4, 30)


def ended(months, days=0):
    """Día de una cita que terminó hace `months` meses (más `days` días) respecto de `PURGE_NOW`."""
    return Purge.months_ago(PURGE_NOW, months).date() - datetime.timedelta(days=days)


class PurgeBookingsCase(EtlTestCase):

    def setUp(self):
        super().setUp()
        for name, value in (('PURGE_BATCH', 500), ('PURGE_PAUSE_MS', 0), ('PURGE_MAX_SECONDS', 600)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(WarehouseEtl, 'warehouse_engine', lambda: self.dw)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.session.execute(text('PRAGMA foreign_keys = ON'))  # SQLite no aplica las FK por defecto; MariaDB sí

    def purge(self, dry_run=False, **kw):
        return Purge.run_purge(dry_run=dry_run, steps=['bookings'], now=PURGE_NOW, **kw)[0]

    def exists(self, booking_id):
        db.session.expire_all()
        return db.session.get(BookingModel, booking_id) is not None


class TestRetentionPeriod(PurgeBookingsCase):

    def test_a_19_month_old_booking_is_deleted_and_a_17_month_old_one_is_kept(self):
        old, recent = self.book(day=ended(19), status=DONE), self.book(day=ended(17), status=DONE, hour=11)
        self.etl()
        result = self.purge()
        self.assertEqual((result.found, result.deleted), (1, 1))
        self.assertFalse(self.exists(old))
        self.assertTrue(self.exists(recent))

    def test_the_boundary_is_the_end_of_the_appointment_eighteen_months_ago(self):
        just_over, just_under = self.book(day=ended(18, days=1), status=DONE), self.book(day=ended(18) + datetime.timedelta(days=1), status=DONE, hour=11)
        self.etl()
        self.purge()
        self.assertFalse(self.exists(just_over))
        self.assertTrue(self.exists(just_under))

    def test_each_local_has_its_own_period(self):
        LocalRetentionSettingsModel.query.delete()
        db.session.add(LocalRetentionSettingsModel(local_id=B, booking_pii_months=12))
        db.session.commit()
        a13, b13 = self.book(local_id=A, day=ended(13), status=DONE), self.book(local_id=B, day=ended(13), status=DONE)
        self.etl()
        self.purge()
        self.assertTrue(self.exists(a13))   # A usa los 18 meses por defecto
        self.assertFalse(self.exists(b13))  # B pidió 12

    def test_a_period_outside_the_range_is_clamped(self):
        db.session.add(LocalRetentionSettingsModel(local_id=A, booking_pii_months=1))  # demasiado corto: se acota al mínimo (6)
        db.session.commit()
        five, seven = self.book(day=ended(5), status=DONE), self.book(day=ended(7), status=DONE, hour=11)
        self.etl()
        self.purge()
        self.assertTrue(self.exists(five))
        self.assertFalse(self.exists(seven))
        self.assertEqual(Purge.booking_retention_months(A, {A: 99}), g.RETENTION_BOOKING_MONTHS_MAX)
        self.assertEqual(Purge.booking_retention_months(A, {}), 18)

    def test_every_status_is_deleted_once_old_enough(self):
        ids = [self.book(day=ended(19), hour=9 + i, status=s) for i, s in enumerate((DONE, CANCELLED, CONFIRMED))]
        self.etl()
        self.assertEqual(self.purge().deleted, 3)
        self.assertFalse(any(self.exists(i) for i in ids))

    def test_months_ago_clamps_the_day_to_the_end_of_the_month(self):
        self.assertEqual(Purge.months_ago(datetime.datetime(2026, 5, 31, 4, 30), 3), datetime.datetime(2026, 2, 28, 4, 30))
        self.assertEqual(Purge.months_ago(datetime.datetime(2026, 12, 13), 18), datetime.datetime(2025, 6, 13))
        self.assertEqual(Purge.months_ago(datetime.datetime(2026, 1, 31), 1), datetime.datetime(2025, 12, 31))


class TestOnlyWhatTheWarehouseHas(PurgeBookingsCase):

    def test_a_booking_the_etl_has_not_copied_is_not_deleted_and_is_reported(self):
        copied = self.book(day=ended(19), status=DONE)
        self.etl()
        pending = self.book(day=ended(19), status=DONE, hour=11)  # creada después de la última sincronización
        result = self.purge()
        self.assertEqual(result.deleted, 1)
        self.assertFalse(self.exists(copied))
        self.assertTrue(self.exists(pending))
        self.assertIn('1 caducadas sin copia verificada', result.note)

    def test_a_booking_whose_state_changed_after_the_copy_is_kept_until_the_next_sync(self):
        b = self.book(day=ended(19), status=CONFIRMED)
        self.etl()
        self.touch(b, T0 + datetime.timedelta(hours=1), status_id=CANCELLED)
        self.assertEqual(self.purge().deleted, 0)
        self.assertTrue(self.exists(b))
        self.etl()
        self.assertEqual(self.purge().deleted, 1)

    def test_without_a_warehouse_nothing_is_deleted(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        with mock.patch.object(WarehouseEtl, 'warehouse_engine', lambda: None):
            result = self.purge()
        self.assertEqual((result.found, result.deleted), (0, 0))
        self.assertIn('sin almacén', result.note)
        self.assertTrue(self.exists(b))

    def test_the_facts_stay_in_the_warehouse_after_the_booking_is_gone(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        self.purge()
        with self.dw.connect() as conn:
            fact = conn.execute(select(fact_booking).where(fact_booking.c.booking_id == b)).first()
        self.assertIsNotNone(fact)
        self.assertEqual(fact.status, 'D')

    def test_a_booking_without_a_worker_is_resolved_through_its_services(self):
        b = self.book(local_id=B, day=ended(13), status=DONE, worker=None)
        db.session.add(LocalRetentionSettingsModel(local_id=B, booking_pii_months=12))
        db.session.commit()
        self.etl()
        self.assertEqual(self.purge().deleted, 1)
        self.assertFalse(self.exists(b))


class TestStrictVerification(PurgeBookingsCase):
    """La verificación contra el almacén es la única barrera de un borrado irreversible: cualquier diferencia conserva la reserva."""

    def old_booking(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        return b

    def update_fact(self, booking_id, **values):
        with self.dw.begin() as conn:
            conn.execute(fact_booking.update().where(fact_booking.c.booking_id == booking_id).values(**values))

    def test_a_fact_of_another_local_with_the_same_booking_id_does_not_verify(self):
        b = self.old_booking()
        self.update_fact(b, local_id=B)
        self.assertEqual(self.purge().deleted, 0)
        self.assertTrue(self.exists(b))

    def test_a_change_after_the_copy_that_does_not_touch_status_or_start_is_detected(self):
        b = self.old_booking()
        booking = db.session.get(BookingModel, b)
        booking.datetime_end = booking.datetime_end - datetime.timedelta(minutes=10)
        db.session.commit()
        self.assertEqual(self.purge().deleted, 0)
        self.assertTrue(self.exists(b))

    def test_a_booking_modified_after_the_last_sync_is_kept_until_the_next_one(self):
        b = self.old_booking()
        db.session.query(BookingModel).filter_by(id=b).update({'datetime_updated': T0 + datetime.timedelta(days=3)})
        db.session.commit()
        self.assertEqual(self.purge().deleted, 0)
        self.etl()
        self.assertEqual(self.purge().deleted, 1)

    def test_the_delete_repeats_the_cutoff(self):
        b = self.old_booking()
        recent_end = datetime.datetime.combine(ended(1), datetime.time(10))
        original = Purge.WarehouseEtl.verified_for_deletion if hasattr(Purge, 'WarehouseEtl') else WarehouseEtl.verified_for_deletion

        def verify_then_the_booking_is_moved_to_the_future(engine, rows):
            ok = original(engine, rows)
            db.session.query(BookingModel).filter_by(id=b).update({'datetime_end': recent_end, 'datetime_init': recent_end - datetime.timedelta(minutes=30)})
            db.session.commit()
            return ok

        with mock.patch.object(WarehouseEtl, 'verified_for_deletion', verify_then_the_booking_is_moved_to_the_future):
            self.assertEqual(self.purge().deleted, 0)
        self.assertTrue(self.exists(b))


class TestSafetyFloorsAndOrphans(PurgeBookingsCase):

    def test_neither_the_environment_nor_a_row_can_go_below_six_months(self):
        with mock.patch.object(g, 'RETENTION_BOOKING_MONTHS_MIN', 0), mock.patch.object(g, 'RETENTION_BOOKING_MONTHS', 1):
            self.assertEqual(Purge.booking_retention_months(A, {}), 6)
            self.assertEqual(Purge.booking_retention_months(A, {A: 1}), 6)
            self.assertEqual(Purge.booking_retention_months(A, {A: -5}), 6)

    def test_an_old_booking_that_no_local_claims_is_kept_and_reported(self):
        b = self.book(day=ended(19), status=DONE, worker=None, services=[])
        self.etl()
        result = self.purge()
        self.assertEqual(result.deleted, 0)
        self.assertTrue(self.exists(b))
        self.assertIn('1 caducadas sin local asignable', result.note)

    def test_the_reconciliation_window_can_never_reach_what_the_purge_may_have_deleted(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        self.purge()
        with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_RECONCILE_DAYS', 5000), self.dw.begin() as conn:
            WarehouseEtl.reconcile_deleted(conn, PURGE_NOW.date())
        with self.dw.connect() as conn:
            fact = conn.execute(select(fact_booking).where(fact_booking.c.booking_id == b)).first()
        self.assertEqual((fact.status, fact.source_deleted), ('D', False))


class TestDryRunAndIdempotence(PurgeBookingsCase):

    def test_dry_run_counts_and_writes_nothing(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        result = self.purge(dry_run=True)
        self.assertEqual((result.found, result.deleted), (1, 0))
        self.assertTrue(self.exists(b))

    def test_a_second_run_finds_nothing(self):
        self.book(day=ended(19), status=DONE)
        self.etl()
        self.purge()
        again = self.purge()
        self.assertEqual((again.found, again.deleted), (0, 0))

    def test_batches_delete_everything_and_unverified_ones_do_not_loop_forever(self):
        with mock.patch.object(g, 'PURGE_BATCH', 2):
            ids = [self.book(day=ended(19), hour=8 + i, status=DONE) for i in range(5)]
            self.etl()
            stuck = self.book(day=ended(19), hour=15, status=DONE)  # sin copiar: se salta en cada lote
            result = self.purge()
        self.assertEqual(result.deleted, 5)
        self.assertFalse(any(self.exists(i) for i in ids))
        self.assertTrue(self.exists(stuck))

    def test_the_time_budget_stops_the_step_and_the_next_run_finishes(self):
        self.book(day=ended(19), status=DONE)
        self.etl()
        expired = mock.Mock(expired=True)
        result = Purge.purge_bookings(PURGE_NOW, False, expired)
        self.assertEqual(result.deleted, 0)
        self.assertIn('tope de tiempo', result.note)
        self.assertEqual(self.purge().deleted, 1)

    def test_the_logs_carry_counts_but_no_personal_data(self):
        from tests.unit.log_support import capture_logs
        self.book(day=ended(19), status=DONE)
        self.etl()
        with capture_logs() as logs:
            self.purge()
            raw, steps = logs.raw(), logs.entries(event='purge.step')
        for secret in ('Secreto', '600111222', 'secreto@example.com', 'no copiar'):
            self.assertNotIn(secret, raw)
        self.assertEqual(steps[0]['data']['deleted'], 1)


class TestWhatGoesWithTheBooking(PurgeBookingsCase):

    def setUp(self):
        super().setUp()
        self.client_id = self.client(A, '34600000001')
        self.b = self.book(day=ended(19), status=DONE, client=self.client_id, origin='S')
        db.session.add(ReminderConsentModel(booking_id=self.b, accepted=True, consent_text='ok', datetime_created=T0))
        db.session.add(BookingStaffCreationModel(booking_id=self.b, worker_id=self.worker[A]))
        db.session.add(ReminderEnrollmentModel(client_id=self.client_id, channel='email', source='allowlist', datetime_created=T0))
        db.session.commit()
        self.etl()

    def test_the_children_go_with_the_booking(self):
        self.assertEqual(self.purge().deleted, 1)
        db.session.expire_all()
        self.assertEqual(ServiceBookingModel.query.filter_by(booking_id=self.b).count(), 0)
        self.assertEqual(ReminderConsentModel.query.filter_by(booking_id=self.b).count(), 0)
        self.assertEqual(BookingStaffCreationModel.query.filter_by(booking_id=self.b).count(), 0)

    def test_the_client_and_their_reminder_preference_survive(self):
        self.purge()
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(ClientModel, self.client_id))
        self.assertEqual(ReminderEnrollmentModel.query.filter_by(client_id=self.client_id).count(), 1)

    def test_deleting_with_the_orm_does_not_fail_either(self):
        booking = db.session.get(BookingModel, self.b)
        db.session.delete(booking)
        db.session.commit()  # passive_deletes: no intenta poner `booking_id` a NULL en `service_booking`
        self.assertEqual(ServiceBookingModel.query.filter_by(booking_id=self.b).count(), 0)


class TestTheDailyTask(PurgeBookingsCase):

    def test_the_daily_run_leaves_bookings_alone_until_they_are_enabled(self):
        b = self.book(day=ended(19), status=DONE)
        self.etl()
        with mock.patch.object(g, 'PURGE_BOOKINGS_ENABLED', False), mock.patch.dict(Purge._STEP_FUNCTIONS, {s: mock.Mock(return_value=Purge.StepResult(s)) for s in
                                                                                                         ('logs', 'reports', 'tokens', 'reminders', 'redis')}):
            names = [r.name for r in Purge.run_purge(dry_run=False, now=PURGE_NOW)]
        self.assertNotIn('bookings', names)
        self.assertTrue(self.exists(b))

    def test_it_runs_when_enabled_and_always_when_asked_by_name(self):
        stubs = {s: mock.Mock(return_value=Purge.StepResult(s)) for s in ('logs', 'reports', 'tokens', 'reminders', 'redis')}
        with mock.patch.object(g, 'PURGE_BOOKINGS_ENABLED', True), mock.patch.dict(Purge._STEP_FUNCTIONS, stubs):
            self.assertIn('bookings', [r.name for r in Purge.run_purge(dry_run=True, now=PURGE_NOW)])
        self.assertEqual([r.name for r in Purge.run_purge(dry_run=True, steps=['bookings'], now=PURGE_NOW)], ['bookings'])
