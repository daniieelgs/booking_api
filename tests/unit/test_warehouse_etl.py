"""ETL del almacén (#222): idempotencia, incremental, backfill, congelado de precio, resúmenes, reservas borradas, capacidad, periodos congelados,
dry-run y ausencia de datos personales. BD operacional y almacén en SQLite en memoria (dos motores distintos, como en producción)."""
import datetime
from unittest import mock

from sqlalchemy import create_engine, func, select
from sqlalchemy.pool import StaticPool

from db import db
from helpers import WarehouseEtl
from helpers.WarehouseEtl import create_schema, run_etl, verified_booking_ids
from helpers.WarehouseSchema import (fact_booking, fact_booking_service, fact_reminder, dim_client, dim_service, etl_state, personal_columns, sum_capacity_day,
                                     sum_client_month, sum_consent_day, sum_day, sum_hour, sum_origin_day, sum_period_clients, sum_reminder_day,
                                     sum_service_day, sum_service_pair_day, sum_status_day, sum_worker_service_day, warehouse_metadata)
from models.booking import BookingModel
from models.closed import ClosedModel
from models.client import ClientModel
from models.local import LocalModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.timetable import TimetableModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
NOW = datetime.datetime(2030, 6, 15, 10, 0)  # «hoy» del ETL
T0 = datetime.datetime(2030, 6, 1, 9, 0)
PENDING, CONFIRMED, DONE, CANCELLED, ABSENT = 1, 2, 3, 4, 5


class EtlTestCase(DbTestCase):

    def seed(self):
        super().seed()
        self.dw = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        create_schema(self.dw)
        self.addCleanup(self.dw.dispose)
        patcher = mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_PAUSE_MS', 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worker, self.service, self.service2 = {}, {}, {}
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid', password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            worker = WorkerModel(name='Eva', last_name='Flores')
            db.session.add_all([group, worker])
            db.session.flush()
            db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
            s1 = ServiceModel(name='Corte', duration=30, price=15.0, work_group_id=group.id)
            s2 = ServiceModel(name='Tinte', duration=60, price=40.0, work_group_id=group.id)
            db.session.add_all([s1, s2])
            db.session.flush()
            self.worker[local_id], self.service[local_id], self.service2[local_id] = worker.id, s1.id, s2.id
        db.session.commit()

    def book(self, local_id=A, day=datetime.date(2030, 6, 20), hour=10, minutes=30, status=CONFIRMED, services=None, client=None, worker='auto',
             updated=T0, created=None, origin='W'):
        init = datetime.datetime.combine(day, datetime.time(hour))
        booking = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=minutes), status_id=status, client_name='Secreto',
                               client_tlf='600111222', client_email='secreto@example.com', comment='no copiar',
                               worker_id=self.worker[local_id] if worker == 'auto' else worker, client_id=client,
                               datetime_created=created or init - datetime.timedelta(days=2), datetime_updated=updated, origin=origin)
        db.session.add(booking)
        db.session.flush()
        for service in (services if services is not None else [self.service[local_id]]):
            db.session.add(ServiceBookingModel(service_id=service, booking_id=booking.id))
        db.session.commit()
        return booking.id

    def client(self, local_id=A, phone='34600000001'):
        c = ClientModel(local_id=local_id, phone_norm=phone, datetime_created=T0)
        db.session.add(c)
        db.session.commit()
        return c.id

    def etl(self, **kw):
        kw.setdefault('now', NOW)
        return run_etl(self.dw, **kw)

    def q(self, stmt):
        with self.dw.connect() as conn:
            return conn.execute(stmt).all()

    def count(self, table):
        return self.q(select(func.count()).select_from(table))[0][0]

    def fact(self, booking_id):
        return self.q(select(fact_booking).where(fact_booking.c.booking_id == booking_id))[0]

    def touch(self, booking_id, when, **fields):
        db.session.query(BookingModel).filter_by(id=booking_id).update({'datetime_updated': when, **fields})
        db.session.commit()


class TestBackfillAndFacts(EtlTestCase):

    def test_copies_a_booking_with_price_duration_and_resolved_local(self):
        b = self.book(services=[self.service[A], self.service2[A]], minutes=90)
        stats = self.etl()
        row = self.fact(b)
        self.assertEqual((row.local_id, row.status, float(row.price), row.duration_min, row.weekday, row.hour), (A, 'C', 55.0, 90, 3, 10))
        self.assertEqual(row.lead_minutes, 2 * 24 * 60)
        self.assertEqual(self.count(fact_booking_service), 2)
        self.assertEqual((stats.bookings, stats.backfill), (1, True))

    def test_the_booking_without_a_worker_resolves_its_local_by_service(self):
        b = self.book(worker=None, services=[self.service[B]])
        self.etl()
        row = self.fact(b)
        self.assertEqual((row.local_id, row.worker_id), (B, None))
        self.assertEqual(self.q(select(sum_day.c.worker_id).where(sum_day.c.local_id == B))[0][0], 0)

    def test_a_booking_with_no_worker_and_no_service_is_skipped_and_counted(self):
        self.book(worker=None, services=[])
        self.assertEqual((self.etl().skipped_no_local, self.count(fact_booking)), (1, 0))

    def test_rerunning_does_not_duplicate_anything(self):
        self.book(services=[self.service[A], self.service2[A]], client=self.client())
        self.etl()
        before = {t.name: self.count(t) for t in warehouse_metadata.sorted_tables}
        self.etl()
        self.etl()
        self.assertEqual({t.name: self.count(t) for t in warehouse_metadata.sorted_tables}, before)

    def test_backfill_runs_in_batches_and_can_resume(self):
        ids = [self.book(hour=8 + i) for i in range(5)]
        with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_BATCH', 2):
            first = self.etl(max_batches=1)
            self.assertEqual((first.bookings, self.count(fact_booking)), (2, 2))
            self.assertIn('backfill incompleto', ' '.join(first.notes))
            self.etl()
        self.assertEqual(self.count(fact_booking), 5)
        names = {r[0] for r in self.q(select(etl_state.c.name))}
        self.assertIn('booking', names)
        self.assertNotIn('booking_backfill', names)
        self.assertEqual(len(ids), 5)


class TestIncremental(EtlTestCase):

    def test_only_changed_bookings_are_reprocessed_and_status_follows(self):
        keep = self.book(updated=T0 - datetime.timedelta(days=1))  # fuera del margen de solape
        change = self.book(hour=11, updated=T0)
        self.etl()
        self.touch(change, T0 + datetime.timedelta(hours=3), status_id=CANCELLED)
        stats = self.etl()
        self.assertEqual(self.fact(change).status, 'X')
        self.assertEqual(self.fact(keep).status, 'C')
        self.assertEqual(stats.bookings, 1)
        self.assertFalse(stats.backfill)

    def test_new_bookings_after_the_mark_are_picked_up(self):
        self.book()
        self.etl()
        later = self.book(hour=12, updated=T0 + datetime.timedelta(days=1))
        self.etl()
        self.assertEqual(self.fact(later).hour, 12)

    def test_the_overlap_margin_catches_a_late_committed_older_timestamp(self):
        self.book(updated=T0 + datetime.timedelta(hours=1))
        self.etl()
        late = self.book(hour=15, updated=T0 + datetime.timedelta(hours=1) - datetime.timedelta(minutes=3))  # más antigua que la marca
        self.etl()
        self.assertEqual(self.count(fact_booking), 2)
        self.assertEqual(self.fact(late).hour, 15)

    def test_price_and_duration_freeze_when_the_booking_closes(self):
        b = self.book(status=CONFIRMED, minutes=30)
        self.etl()
        self.assertEqual(float(self.fact(b).price), 15.0)
        self.touch(b, T0 + datetime.timedelta(hours=1), status_id=DONE)
        self.etl()
        db.session.query(ServiceModel).filter_by(id=self.service[A]).update({'price': 99.0})
        db.session.commit()
        self.touch(b, T0 + datetime.timedelta(hours=2), datetime_end=datetime.datetime(2030, 6, 20, 12, 0))
        self.etl()
        row = self.fact(b)
        self.assertEqual((row.status, float(row.price), row.duration_min), ('D', 15.0, 30))

    def _raise_price_and_reprocess(self, booking_id):
        db.session.query(ServiceModel).filter_by(id=self.service[A]).update({'price': 20.0})
        db.session.commit()
        self.touch(booking_id, T0 + datetime.timedelta(hours=2))
        self.etl()

    def test_an_open_booking_keeps_the_price_it_was_booked_with(self):
        b = self.book(status=CONFIRMED)
        self.etl()
        self._raise_price_and_reprocess(b)
        self.assertEqual(float(self.fact(b).price), 15.0)
        self.assertEqual([float(r[0]) for r in self.q(select(fact_booking_service.c.price).where(fact_booking_service.c.booking_id == b))], [15.0])
        # la dimensión sí lleva el precio vigente del catálogo
        self.assertEqual(float(self.q(select(dim_service.c.price).where(dim_service.c.service_id == self.service[A]))[0][0]), 20.0)

    def test_a_line_without_stored_price_follows_the_current_catalog(self):
        b = self.book(status=CONFIRMED)
        db.session.query(ServiceBookingModel).filter_by(booking_id=b).update({'price': None})
        db.session.commit()
        self.etl()
        self._raise_price_and_reprocess(b)
        self.assertEqual(float(self.fact(b).price), 20.0)

    def test_moving_a_booking_to_another_day_rebuilds_both_days(self):
        b = self.book(day=datetime.date(2030, 6, 20))
        self.etl()
        self.touch(b, T0 + datetime.timedelta(hours=1), datetime_init=datetime.datetime(2030, 6, 22, 10), datetime_end=datetime.datetime(2030, 6, 22, 10, 30))
        self.etl()
        days = {r[0] for r in self.q(select(sum_day.c.day).where(sum_day.c.active > 0))}
        self.assertEqual(days, {datetime.date(2030, 6, 22)})


class TestSummaries(EtlTestCase):

    def test_day_summaries_count_active_cancelled_revenue_and_minutes(self):
        day = datetime.date(2030, 6, 20)
        self.book(day=day, hour=10, minutes=30)
        self.book(day=day, hour=10, minutes=60, services=[self.service2[A]])
        self.book(day=day, hour=11, status=CANCELLED)
        self.etl()
        row = self.q(select(sum_day).where(sum_day.c.day == day))[0]
        self.assertEqual((row.active, row.cancelled, float(row.revenue), row.minutes), (2, 1, 55.0, 90))
        hours = {r.hour: (r.bookings, r.minutes) for r in self.q(select(sum_hour))}
        self.assertEqual(hours, {10: (2, 90)})
        self.assertEqual({r.status: r.bookings for r in self.q(select(sum_status_day))}, {'C': 2, 'X': 1})

    def test_services_pairs_and_worker_service_breakdown(self):
        day = datetime.date(2030, 6, 20)
        self.book(day=day, services=[self.service[A], self.service2[A]])
        self.book(day=day, hour=12, services=[self.service[A]])
        self.etl()
        by_service = {r.service_id: (r.bookings, float(r.revenue)) for r in self.q(select(sum_service_day))}
        self.assertEqual(by_service, {self.service[A]: (2, 30.0), self.service2[A]: (1, 40.0)})
        pair = self.q(select(sum_service_pair_day))
        self.assertEqual([(p.service_a, p.service_b, p.bookings) for p in pair], [(self.service[A], self.service2[A], 1)])
        self.assertEqual(self.count(sum_worker_service_day), 2)

    def test_locals_never_mix(self):
        self.book(A)
        self.book(B, services=[self.service2[B]])
        self.etl()
        self.assertEqual({r.local_id: float(r.revenue) for r in self.q(select(sum_day))}, {A: 15.0, B: 40.0})

    def test_consent_is_copied_to_the_fact_and_counted(self):
        yes, no, none = self.book(), self.book(hour=11), self.book(hour=12)
        db.session.add_all([ReminderConsentModel(booking_id=yes, accepted=True, consent_text='t', datetime_created=T0),
                            ReminderConsentModel(booking_id=no, accepted=False, consent_text='t', datetime_created=T0)])
        db.session.commit()
        self.etl()
        self.assertEqual([self.fact(i).reminder_consent for i in (yes, no, none)], ['A', 'D', '-'])
        self.assertEqual({r.consent: r.bookings for r in self.q(select(sum_consent_day))}, {'A': 1, 'D': 1, '-': 1})

    def test_reminders_are_copied_and_summarised_per_channel_and_status(self):
        b = self.book()
        db.session.add_all([ReminderModel(booking_id=b, appointment_start=datetime.datetime(2030, 6, 20, 10), channel='email', status='sent',
                                          next_attempt_at=T0, datetime_created=T0, datetime_updated=T0)])
        db.session.commit()
        stats = self.etl()
        self.assertEqual(stats.reminders, 1)
        self.assertEqual([(r.channel, r.status, r.reminders) for r in self.q(select(sum_reminder_day))], [('email', 'sent', 1)])
        self.assertEqual(self.count(fact_reminder), 1)


class TestOrigin(EtlTestCase):
    """Origen de la reserva (#248): se copia al hecho y se resume por día solo con las reservas activas."""

    def test_the_fact_keeps_the_origin_and_the_summary_counts_active_bookings_and_revenue_by_origin(self):
        day = datetime.date(2030, 6, 20)
        web = self.book(day=day, hour=10)
        self.book(day=day, hour=11, origin='S', services=[self.service2[A]])
        self.book(day=day, hour=12, origin='O')
        self.book(day=day, hour=13, origin='W', status=CANCELLED)
        self.book(day=day, hour=14, origin='S', status=ABSENT)
        self.etl()
        self.assertEqual(self.fact(web).origin, 'W')
        rows = {r.origin: (r.bookings, float(r.revenue)) for r in self.q(select(sum_origin_day))}
        self.assertEqual(rows, {'W': (1, 15.0), 'S': (1, 40.0), 'O': (1, 15.0)})

    def test_the_origin_summary_matches_the_day_summary(self):
        day = datetime.date(2030, 6, 20)
        for hour, origin in ((9, 'W'), (10, 'S'), (11, 'A')):
            self.book(day=day, hour=hour, origin=origin)
        self.etl()
        self.assertEqual(sum(r.bookings for r in self.q(select(sum_origin_day))), sum(r.active for r in self.q(select(sum_day))))
        self.assertEqual(sum(float(r.revenue) for r in self.q(select(sum_origin_day))), sum(float(r.revenue) for r in self.q(select(sum_day))))

    def test_a_status_change_moves_the_booking_out_of_the_origin_summary_and_keeps_its_origin(self):
        b = self.book(day=datetime.date(2030, 6, 20), origin='S')
        self.etl()
        self.assertEqual(sum(r.bookings for r in self.q(select(sum_origin_day))), 1)
        self.touch(b, T0 + datetime.timedelta(hours=2), status_id=CANCELLED)
        self.etl()
        self.assertEqual(self.q(select(sum_origin_day)), [])
        self.assertEqual(self.fact(b).origin, 'S')


class TestAbsent(EtlTestCase):
    """Ausente (#249): ni reserva activa ni ingreso ni visita; sí cuenta en el estado y se guarda con su precio (ingreso perdido)."""

    def test_an_absent_booking_is_not_active_revenue_or_occupancy_but_is_counted_as_a_status(self):
        day = datetime.date(2030, 6, 20)
        self.book(day=day, hour=10, minutes=30, status=DONE)
        self.book(day=day, hour=11, minutes=60, status=ABSENT, services=[self.service2[A]])
        self.book(day=day, hour=12, status=CANCELLED)
        self.etl()
        row = self.q(select(sum_day).where(sum_day.c.day == day))[0]
        self.assertEqual((row.active, row.cancelled, float(row.revenue), row.minutes), (1, 1, 15.0, 30))
        self.assertEqual({r.hour: r.bookings for r in self.q(select(sum_hour))}, {10: 1})
        self.assertEqual({r.status: r.bookings for r in self.q(select(sum_status_day))}, {'D': 1, 'N': 1, 'X': 1})
        self.assertEqual({r.service_id: r.bookings for r in self.q(select(sum_service_day))}, {self.service[A]: 1})

    def test_the_fact_keeps_the_absence_with_its_frozen_price_for_the_lost_revenue(self):
        b = self.book(day=datetime.date(2030, 6, 20), status=ABSENT, services=[self.service2[A]])
        self.etl()
        f = self.fact(b)
        self.assertEqual((f.status, float(f.price)), ('N', 40.0))

    def test_a_confirmed_booking_marked_absent_later_leaves_the_activity_and_the_clients(self):
        c = self.client()
        b = self.book(day=datetime.date(2030, 6, 20), client=c)
        self.etl()
        self.assertEqual(self.q(select(sum_day.c.active))[0][0], 1)
        self.touch(b, T0 + datetime.timedelta(hours=2), status_id=ABSENT)
        self.etl()
        self.assertEqual(sum(r[0] for r in self.q(select(sum_day.c.active))), 0)
        self.assertEqual(self.q(select(dim_client)), [])  # una ausencia no es una visita

    def test_an_absent_booking_does_not_count_for_the_clients_visits(self):
        c = self.client()
        self.book(day=datetime.date(2030, 6, 20), client=c)
        self.book(day=datetime.date(2030, 6, 25), hour=11, client=c, status=ABSENT)
        self.etl()
        d = self.q(select(dim_client))[0]
        self.assertEqual(d.last_booking_day, datetime.date(2030, 6, 20))
        m = self.q(select(sum_client_month))[0]
        self.assertEqual(m.bookings, 1)


class TestClients(EtlTestCase):

    def test_dim_client_and_monthly_ranking_use_only_the_reference(self):
        c = self.client()
        self.book(day=datetime.date(2030, 6, 20), client=c)
        self.book(day=datetime.date(2030, 6, 25), hour=11, client=c)
        self.book(day=datetime.date(2030, 6, 26), hour=11, client=c, status=CANCELLED)
        self.etl()
        d = self.q(select(dim_client))[0]
        self.assertEqual((d.client_ref, d.first_booking_day, d.last_booking_day), (c, datetime.date(2030, 6, 20), datetime.date(2030, 6, 25)))
        m = self.q(select(sum_client_month))[0]
        self.assertEqual((m.client_ref, m.month, m.bookings, float(m.revenue)), (c, datetime.date(2030, 6, 1), 2, 30.0))

    def test_closed_months_and_years_are_frozen_once_and_do_not_change_when_the_client_is_erased(self):
        c1, c2 = self.client(phone='34600000001'), self.client(phone='34600000002')
        self.book(day=datetime.date(2029, 3, 5), client=c1)
        self.book(day=datetime.date(2029, 3, 6), hour=11, client=c1)
        self.book(day=datetime.date(2029, 3, 7), hour=12, client=c2)
        self.etl()
        march = [r for r in self.q(select(sum_period_clients)) if (r.period, r.period_start) == ('M', datetime.date(2029, 3, 1))][0]
        self.assertEqual((march.distinct_clients, march.new_clients, march.repeat_clients), (2, 2, 1))
        year = [r for r in self.q(select(sum_period_clients)) if r.period == 'Y'][0]
        self.assertEqual((year.period_start, year.distinct_clients), (datetime.date(2029, 1, 1), 2))
        # se borra un cliente (y sus hechos pierden la referencia): lo congelado no cambia
        db.session.query(ClientModel).filter_by(id=c1).delete()
        db.session.commit()
        self.etl()
        again = [r for r in self.q(select(sum_period_clients)) if (r.period, r.period_start) == ('M', datetime.date(2029, 3, 1))][0]
        self.assertEqual((again.distinct_clients, again.frozen_at), (march.distinct_clients, march.frozen_at))

    def test_the_current_month_is_not_frozen(self):
        self.book(day=datetime.date(2030, 6, 20), client=self.client())
        self.etl()
        self.assertEqual(self.count(sum_period_clients), 0)


class TestReconcileAndCapacity(EtlTestCase):

    def test_a_recent_booking_deleted_by_hand_is_marked_cancelled(self):
        b = self.book(day=datetime.date(2030, 6, 20))
        self.etl()
        db.session.query(ServiceBookingModel).filter_by(booking_id=b).delete()
        db.session.query(BookingModel).filter_by(id=b).delete()
        db.session.commit()
        stats = self.etl()
        row = self.fact(b)
        self.assertEqual((row.status, row.source_deleted, stats.reconciled_deleted), ('X', True, 1))
        self.assertEqual(self.q(select(sum_day.c.cancelled))[0][0], 1)

    def test_an_old_booking_removed_by_retention_keeps_its_fact(self):
        b = self.book(day=datetime.date(2029, 1, 10))  # mucho antes de la ventana de reconciliación
        self.etl()
        db.session.query(ServiceBookingModel).filter_by(booking_id=b).delete()
        db.session.query(BookingModel).filter_by(id=b).delete()
        db.session.commit()
        stats = self.etl()
        self.assertEqual((self.fact(b).status, self.fact(b).source_deleted, stats.reconciled_deleted), ('C', False, 0))

    def test_capacity_is_the_timetable_minus_closed_time_per_worker(self):
        for weekday_id in range(1, 8):
            db.session.add(TimetableModel(opening_time=datetime.time(9), closing_time=datetime.time(13), local_id=A, weekday_id=weekday_id))
        db.session.add(ClosedModel(datetime_init=datetime.datetime(2030, 6, 20, 0), datetime_end=datetime.datetime(2030, 6, 20, 23, 59), local_id=A))
        db.session.add(ClosedModel(datetime_init=datetime.datetime(2030, 6, 21, 11), datetime_end=datetime.datetime(2030, 6, 21, 13), local_id=A))
        db.session.commit()
        self.book(day=datetime.date(2030, 6, 18))
        self.etl()
        cap = {r.day: r.minutes for r in self.q(select(sum_capacity_day).where(sum_capacity_day.c.local_id == A))}
        self.assertEqual((cap[datetime.date(2030, 6, 18)], cap[datetime.date(2030, 6, 20)], cap[datetime.date(2030, 6, 21)]), (240, 0, 120))
        self.assertEqual(self.q(select(func.sum(sum_capacity_day.c.minutes)).where(sum_capacity_day.c.local_id == B))[0][0], 0)  # B no tiene horario


class TestDryRunAndGuarantees(EtlTestCase):

    def test_dry_run_counts_and_writes_nothing(self):
        self.book()
        stats = self.etl(dry_run=True)
        self.assertEqual((stats.bookings, stats.dry_run), (1, True))
        self.assertEqual(sum(self.count(t) for t in warehouse_metadata.sorted_tables), 0)

    def test_no_personal_value_reaches_the_warehouse(self):
        c = self.client()
        self.book(client=c)
        self.etl()
        dump = ' '.join(str(v) for t in warehouse_metadata.sorted_tables for row in self.q(select(t)) for v in row).lower()
        for secret in ('secreto', '600111222', 'example.com', 'no copiar', '34600000001'):
            self.assertNotIn(secret, dump)

    def test_the_schema_has_no_personal_columns(self):
        self.assertEqual(personal_columns(), [])

    def test_verified_booking_ids_only_lists_matching_facts(self):
        ok, changed, missing = self.book(), self.book(hour=11), self.book(hour=12)
        db.session.query(BookingModel).filter_by(id=missing).update({'datetime_updated': T0 + datetime.timedelta(days=9)})
        db.session.commit()
        with mock.patch.object(WarehouseEtl, '_fetch_bookings_by_id', side_effect=lambda a, n: [r for r in WarehouseEtl.db.session.query(
                BookingModel.id, BookingModel.datetime_init, BookingModel.datetime_end, BookingModel.status_id, BookingModel.worker_id,
                BookingModel.client_id, BookingModel.datetime_created, BookingModel.datetime_updated, BookingModel.origin).filter(BookingModel.id.in_([ok, changed])
                                                                                                         ).filter(BookingModel.id > a).all()]):
            self.etl()
        init = lambda i: db.session.get(BookingModel, i).datetime_init  # noqa: E731
        got = verified_booking_ids(self.dw, [(ok, 'C', init(ok)), (changed, 'X', init(changed)), (missing, 'C', init(missing))])
        self.assertEqual(got, {ok})

    def test_engine_is_none_without_a_uri(self):
        with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_DATABASE_URI', ''), mock.patch.object(WarehouseEtl, '_engine', None):
            self.assertIsNone(WarehouseEtl.warehouse_engine())
            with self.assertRaises(RuntimeError):
                run_etl()
