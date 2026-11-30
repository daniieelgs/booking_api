"""Barrido de recordatorios (F1.8): qué reservas reciben fila `reminder`, qué se encola, el orden barato-a-caro, la idempotencia, los
lotes y los límites. BD de test (SQLite); Redis y Celery se sustituyen (marcas en un dict y una lista de ids encolados)."""
import datetime
from unittest import mock

from sqlalchemy import event

from db import db
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from helpers import ReminderSweep as sw
from models.blocked_email import BlockedEmailModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderQuietHoursModel, LocalReminderSettingsModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
NOW = datetime.datetime(2030, 6, 1, 8, 0)  # UTC; las 10:00 en Madrid
START = datetime.datetime(2030, 6, 2, 9, 0)  # hora local: su recordatorio venció ayer a las 09:00 (hace 25 h)
CREATED = datetime.datetime(2030, 5, 20, 9, 0)  # UTC
MIN = datetime.timedelta(minutes=1)
CONFIRMED, CANCELLED = 2, 4  # ids de estado de DbTestCase


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class FakeRedis:
    """`set_key_if_absent` / `delete_key_value_cache` sobre un dict, con la caída de Redis simulable."""

    def __init__(self):
        self.keys, self.down = {}, False

    def set(self, key, value, exp=None, **_):
        if self.down:
            raise ConnectionError('redis down')
        if key in self.keys:
            return False
        self.keys[key] = value
        return True

    def delete(self, key, **_):
        self.keys.pop(key, None)


class SweepTestCase(DbTestCase):

    def setUp(self):
        self.redis, self.clock, self.queued, self.pauses = FakeRedis(), Clock(), [], []
        for patcher in (mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 0),
                        mock.patch('globals.REMINDER_SWEEP_BATCH', 200), mock.patch('globals.REMINDER_SWEEP_PAUSE_MS', 100),
                        mock.patch('globals.REMINDER_SWEEP_MAX_SECONDS', 120), mock.patch('globals.REMINDER_SWEEP_MINUTES', 5),
                        mock.patch.object(cfg, '_clock', self.clock), mock.patch.object(sw, '_clock', self.clock),
                        mock.patch.object(sw, '_sleep', self.pauses.append),
                        mock.patch.object(sw, 'set_key_if_absent', self.redis.set),
                        mock.patch.object(sw, 'delete_key_value_cache', self.redis.delete)):
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg.invalidate_cache()
        self.addCleanup(cfg.invalidate_cache)
        super().setUp()

    def seed(self):
        super().seed()
        self.workers = {}
        for local_id, phone in ((A, '600000000'), (B, '600000001')):
            db.session.add(LocalModel(id=local_id, name='L' + local_id[0], tlf=phone, email=local_id[0] + '@example.com',
                                      location='Europe/Madrid', password='x'))
            group, worker = WorkGroupModel(name='G', local_id=local_id), WorkerModel(name='W')
            db.session.add_all([group, worker])
            db.session.flush()
            db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
            self.workers[local_id] = worker.id
        db.session.add(LocalReminderSettingsModel(local_id=A, enabled=True, rollout_mode='all', datetime_created=CREATED,
                                                  datetime_updated=CREATED))
        db.session.commit()
        self.booking = self.add_booking()

    def add_booking(self, local_id=A, tlf='600000000', email='ana@example.com', start=START, created=CREATED, status_id=CONFIRMED,
                    consent=True, client_id=None):
        booking = BookingModel(datetime_init=start, datetime_end=start + datetime.timedelta(hours=1), status_id=status_id,
                               client_tlf=tlf, client_email=email, worker_id=self.workers[local_id], client_id=client_id,
                               datetime_created=created, datetime_updated=created)
        db.session.add(booking)
        db.session.commit()
        if consent is not None:
            db.session.add(ReminderConsentModel(booking_id=booking.id, accepted=consent, consent_text='Texto',
                                                datetime_created=created))
            db.session.commit()
        return booking

    def db_clear_first(self):  # la reserva de partida no interesa en este caso
        ReminderConsentModel.query.filter_by(booking_id=self.booking.id).delete()
        db.session.commit()

    def add_client(self, phone='34600000000', local_id=A):
        client = ClientModel(local_id=local_id, phone_norm=phone, datetime_created=CREATED)
        db.session.add(client)
        db.session.commit()
        return client

    def update_settings(self, local_id=A, **fields):
        LocalReminderSettingsModel.query.filter_by(local_id=local_id).update(fields)
        db.session.commit()
        cfg.invalidate_cache()

    def run_sweep(self, now=NOW):
        return sw.sweep(self.queued.append, now=now)

    def rows(self):
        db.session.expire_all()
        return ReminderModel.query.order_by(ReminderModel.id).all()

    def count_queries(self, work):
        count = []
        listener = lambda *args: count.append(args[2])
        event.listen(db.engine, 'before_cursor_execute', listener)
        try:
            return work(), list(count)
        finally:
            event.remove(db.engine, 'before_cursor_execute', listener)


class TestCreatingRows(SweepTestCase):

    def test_an_eligible_booking_gets_a_pending_email_row_due_at_its_send_time_and_is_enqueued(self):
        stats = self.run_sweep()

        (row,) = self.rows()
        self.assertEqual((row.booking_id, row.appointment_start, row.channel, row.status, row.attempts),
                         (self.booking.id, START, 'email', 'pending', 0))
        self.assertEqual(row.next_attempt_at, datetime.datetime(2030, 6, 1, 7, 0))  # 09:00 Madrid del día anterior, en UTC
        self.assertEqual((stats.created, stats.enqueued, self.queued), (1, 1, [row.id]))

    def test_a_late_booking_is_due_when_it_was_created(self):
        created = datetime.datetime(2030, 6, 1, 7, 30)  # creada hace 30 min, con la cita en 23 h
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 2, 9, 30), created=created)
        self.db_clear_first()

        self.run_sweep()

        row = ReminderModel.query.filter_by(booking_id=2).one()
        self.assertEqual(row.next_attempt_at, created)
        self.assertIn(row.id, self.queued)

    def test_a_late_booking_created_in_database_server_time_is_due_when_it_was_created(self):
        """Regresión (#162): en la BD real un trigger escribe `datetime_created` con la hora de reloj del servidor (Madrid), no UTC."""
        self.db_clear_first()
        # creada a las 10:30 de reloj (08:30 UTC), con la cita a las 09:00 del día siguiente: el envío ideal (09:00 de hoy) ya pasó
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 2, 9, 0), created=datetime.datetime(2030, 6, 1, 10, 30))

        stats = self.run_sweep(now=datetime.datetime(2030, 6, 1, 9, 0))  # 11:00 en Madrid, 09:00 UTC

        row = ReminderModel.query.filter_by(booking_id=2).one()
        self.assertEqual(row.next_attempt_at, datetime.datetime(2030, 6, 1, 8, 30))  # vence al crearse, en UTC
        self.assertEqual((stats.enqueued, self.queued), (1, [row.id]))  # ya venció: sale en esta pasada, no 2 h después

    def test_the_same_in_winter_with_one_hour_of_offset(self):
        self.db_clear_first()
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 1, 16, 9, 0), created=datetime.datetime(2030, 1, 15, 10, 30))

        self.run_sweep(now=datetime.datetime(2030, 1, 15, 10, 0))  # 11:00 en Madrid

        self.assertEqual(ReminderModel.query.filter_by(booking_id=2).one().next_attempt_at, datetime.datetime(2030, 1, 15, 9, 30))

    def test_the_database_timezone_setting_is_honoured(self):
        self.db_clear_first()
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 2, 9, 0), created=datetime.datetime(2030, 6, 1, 8, 30))

        with mock.patch('globals.DATABASE_TIMEZONE', 'UTC'):  # un servidor de BD en UTC: 08:30 es 08:30 UTC
            self.run_sweep(now=datetime.datetime(2030, 6, 1, 9, 0))

        self.assertEqual(ReminderModel.query.filter_by(booking_id=2).one().next_attempt_at, datetime.datetime(2030, 6, 1, 8, 30))

    def test_a_booking_without_a_creation_date_uses_the_appointment_as_a_local_time(self):
        self.db_clear_first()
        booking = self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 2, 9, 0))
        BookingModel.query.filter_by(id=booking.id).update({'datetime_created': None})
        db.session.commit()

        self.run_sweep(now=datetime.datetime(2030, 6, 1, 9, 0))

        self.assertEqual(ReminderModel.query.filter_by(booking_id=booking.id).count(), 1)

    def test_a_due_time_inside_the_quiet_hours_is_moved_to_the_start_of_the_quiet_window(self):
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=datetime.time(21, 0), quiet_end=datetime.time(8, 0),
                                                    datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        cfg.invalidate_cache()
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 2, 7, 0))  # su envío ideal: 07:00 de ayer, en silencio

        self.run_sweep(now=datetime.datetime(2030, 6, 1, 12, 0))  # 14:00 en Madrid, fuera del silencio

        row = ReminderModel.query.filter_by(booking_id=2).one()
        self.assertEqual(row.next_attempt_at, datetime.datetime(2030, 5, 31, 19, 0))  # 21:00 Madrid del día anterior

    def test_nothing_is_enqueued_while_the_local_is_in_its_quiet_hours_but_the_row_is_created(self):
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=datetime.time(9, 0), quiet_end=datetime.time(11, 0),
                                                    datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        cfg.invalidate_cache()

        stats = self.run_sweep()  # son las 10:00 en Madrid: en silencio

        self.assertEqual((len(self.rows()), stats.created, stats.enqueued, self.queued), (1, 1, 0, []))

    def test_a_booking_with_less_than_the_minimum_notice_gets_no_row(self):
        self.update_settings(min_minutes=60)
        self.add_booking(tlf='600000001', start=datetime.datetime(2030, 6, 1, 10, 30))  # en 30 min (hora local)

        self.run_sweep()

        self.assertEqual([r.booking_id for r in self.rows()], [self.booking.id])


class TestWhoIsSkipped(SweepTestCase):

    def assert_skipped(self, reason=None):
        stats = self.run_sweep()
        self.assertEqual((self.rows(), self.queued), ([], []))
        if reason:
            self.assertEqual(stats.skipped[reason], 1)

    def test_no_consent_row(self):
        self.db_clear_first()
        self.assert_skipped()

    def test_consent_refused(self):
        ReminderConsentModel.query.update({'accepted': False})
        db.session.commit()
        self.assert_skipped()

    def test_cancelled_booking(self):
        BookingModel.query.update({'status_id': CANCELLED})
        db.session.commit()
        self.assert_skipped()

    def test_appointment_beyond_the_window(self):
        BookingModel.query.update({'datetime_init': datetime.datetime(2030, 6, 5, 9, 0)})
        db.session.commit()
        self.assert_skipped()

    def test_appointment_already_past(self):
        BookingModel.query.update({'datetime_init': datetime.datetime(2030, 5, 31, 9, 0)})
        db.session.commit()
        self.assert_skipped()

    def test_blocked_email(self):
        db.session.add(BlockedEmailModel(local_id=A, email_norm='ana@example.com', source='unsubscribe', datetime_created=CREATED))
        db.session.commit()
        self.assert_skipped('blocked')

    def test_no_email(self):
        BookingModel.query.update({'client_email': None})
        db.session.commit()
        self.assert_skipped('no_destination')

    def test_the_latest_decision_of_the_client_wins(self):
        client = self.add_client()
        BookingModel.query.update({'client_id': client.id})
        later = self.add_booking(created=datetime.datetime(2030, 5, 25, 9, 0), start=datetime.datetime(2030, 6, 20, 9, 0),
                                 consent=False, client_id=client.id)
        db.session.commit()
        self.assert_skipped('client_opt_out')
        self.assertIsNotNone(later.id)

    def test_the_client_is_resolved_by_the_current_phone_not_by_a_stale_client_id(self):
        stale = self.add_client(phone='34699999999')  # el client_id de la reserva apunta a otra persona
        refuser = self.add_client(phone='34600000000')  # el teléfono actual es de quien rechazó
        BookingModel.query.update({'client_id': stale.id})
        self.add_booking(created=datetime.datetime(2030, 5, 25, 9, 0), start=datetime.datetime(2030, 6, 20, 9, 0),
                         consent=False, client_id=refuser.id)
        db.session.commit()
        self.assert_skipped('client_opt_out')

    def test_allowlist_requires_enrollment(self):
        client = self.add_client()
        self.update_settings(rollout_mode='allowlist')
        self.assert_skipped('not_enrolled')

        db.session.add(ReminderEnrollmentModel(client_id=client.id, channel='email', source='allowlist', datetime_created=CREATED))
        db.session.commit()
        self.run_sweep()
        self.assertEqual(len(self.rows()), 1)

    def test_local_switched_off(self):
        self.update_settings(enabled=False)
        stats = self.run_sweep()
        self.assertEqual((self.rows(), stats.locals, stats.scanned), ([], 0, 0))

    def test_a_local_without_settings_is_not_touched(self):
        self.add_booking(local_id=B, tlf='600000009', email='b@example.com')
        self.run_sweep()
        self.assertEqual({r.booking_id for r in self.rows()}, {self.booking.id})

    def test_a_whatsapp_channel_is_left_for_phase_two(self):
        self.update_settings(channel='whatsapp')
        BookingModel.query.update({'client_tlf': '600000000'})
        client = self.add_client()
        db.session.add(ReminderEnrollmentModel(client_id=client.id, channel='whatsapp', source='allowlist', datetime_created=CREATED))
        db.session.commit()

        self.run_sweep()

        for row in self.rows():
            self.assertEqual(row.channel, 'email')

    def test_the_same_phone_in_another_local_is_another_client(self):
        self.add_client(local_id=B)  # mismo teléfono, otro local
        self.update_settings(rollout_mode='allowlist')
        db.session.add(ReminderEnrollmentModel(client_id=ClientModel.query.filter_by(local_id=B).one().id, channel='email',
                                               source='allowlist', datetime_created=CREATED))
        db.session.commit()
        self.assert_skipped('not_enrolled')


class TestSeveralLocals(SweepTestCase):

    def test_each_local_uses_its_own_settings_and_workers(self):
        db.session.add(LocalReminderSettingsModel(local_id=B, enabled=True, rollout_mode='all', hours_before=2,
                                                  datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        cfg.invalidate_cache()
        in_b_far = self.add_booking(local_id=B, tlf='600000002', email='b@example.com')  # a 25 h: fuera de las 2 h de B
        in_b_near = self.add_booking(local_id=B, tlf='600000003', email='c@example.com', start=datetime.datetime(2030, 6, 1, 11, 30))

        self.run_sweep()

        self.assertEqual({r.booking_id for r in self.rows()}, {self.booking.id, in_b_near.id})
        self.assertNotIn(in_b_far.id, {r.booking_id for r in self.rows()})


class TestIdempotency(SweepTestCase):

    def test_repeating_the_sweep_creates_and_enqueues_once(self):
        first, second = self.run_sweep(), self.run_sweep()

        self.assertEqual((len(self.rows()), first.created, second.created), (1, 1, 0))
        self.assertEqual(second.scanned, 0)  # el anti-join la deja fuera en SQL: no se relee cada pasada
        self.assertEqual(len(self.queued), 1)  # la marca de Redis evita reencolar mientras la cola va retrasada

    def test_without_the_redis_marks_a_row_is_enqueued_again_but_never_duplicated(self):
        self.run_sweep()
        self.redis.keys.clear()
        self.run_sweep()

        self.assertEqual((len(self.rows()), len(self.queued)), (1, 2))

    def test_a_row_that_already_exists_is_not_inserted_again_even_with_a_stale_read(self):
        rcl.create_reminder(self.booking.id, START, 'email', NOW, now=NOW)
        with mock.patch.object(sw, '_candidates', side_effect=[[mock.Mock(id=self.booking.id, datetime_init=START,
                                                                          datetime_created=CREATED, client_tlf='600000000',
                                                                          client_email='ana@example.com')], []]):
            stats = self.run_sweep()

        self.assertEqual((len(self.rows()), stats.created), (1, 0))

    def test_a_moved_appointment_gets_its_own_row(self):
        self.run_sweep()
        BookingModel.query.update({'datetime_init': datetime.datetime(2030, 6, 2, 8, 0)})
        db.session.commit()

        self.run_sweep()

        self.assertEqual(sorted(r.appointment_start for r in self.rows()), [datetime.datetime(2030, 6, 2, 8, 0), START])

    def test_no_sweep_runs_while_another_holds_the_lock(self):
        self.redis.keys[sw.LOCK_KEY] = 1

        stats = self.run_sweep()

        self.assertEqual((stats.locked, stats.created, self.rows(), self.queued), (True, 0, [], []))
        self.assertIn(sw.LOCK_KEY, self.redis.keys)  # no suelta un lock que no es suyo

    def test_the_lock_is_released_at_the_end(self):
        self.run_sweep()
        self.assertNotIn(sw.LOCK_KEY, self.redis.keys)

    def test_redis_down_does_not_stop_the_sweep_nor_duplicate_anything(self):
        self.redis.down = True

        first = self.run_sweep()
        self.run_sweep()

        self.assertEqual((len(self.rows()), first.created), (1, 1))
        self.assertEqual(len(self.queued), 2)  # sin marcas se encola de nuevo; el claim de F1.6 evita el segundo envío


class TestEnqueuingDueRows(SweepTestCase):

    def make_row(self, status='pending', due=NOW - MIN, attempts=0, start=START):
        row = rcl.create_reminder(self.booking.id, start, 'email', due, now=NOW)
        ReminderModel.query.filter_by(id=row.id).update({'status': status, 'attempts': attempts})
        db.session.commit()
        return row

    def test_a_pending_row_that_is_due_is_enqueued(self):
        row = self.make_row()
        self.run_sweep()
        self.assertEqual(self.queued, [row.id])

    def test_a_retry_not_yet_due_is_left_alone_and_a_due_one_goes(self):
        row = self.make_row(due=NOW + 15 * MIN, attempts=1)
        self.run_sweep()
        self.assertEqual(self.queued, [])

        self.run_sweep(now=NOW + 16 * MIN)
        self.assertEqual(self.queued, [row.id])

    def test_sent_and_terminal_rows_are_never_enqueued(self):
        for days, status in enumerate(('sent', 'cancelled', 'abandoned', 'opted_out', 'sending')):
            self.make_row(status=status, start=START + datetime.timedelta(days=days))
        self.run_sweep()
        self.assertEqual(self.queued, [])

    def test_a_row_of_a_local_that_is_off_is_not_enqueued(self):
        self.make_row()
        self.update_settings(enabled=False)
        self.run_sweep()
        self.assertEqual(self.queued, [])

    def test_expired_claims_are_recovered(self):
        row = self.make_row(due=NOW - 30 * MIN)
        self.assertEqual(rcl.claim(row.id, now=NOW - 20 * MIN), 1)  # reclamada hace 20 min: caducó a los 10

        stats = self.run_sweep()

        self.assertEqual(stats.recovered, 1)
        db.session.expire_all()
        self.assertEqual(db.session.get(ReminderModel, row.id).status, 'pending')


class TestLimitsAndCost(SweepTestCase):

    def test_with_the_system_off_the_sweep_does_not_touch_the_database_at_all(self):
        with mock.patch('globals.REMINDER_ENABLED', False):
            stats, queries = self.count_queries(self.run_sweep)

        self.assertEqual((stats.off, queries, self.rows(), self.queued, self.redis.keys), (True, [], [], [], {}))

    def test_the_query_count_does_not_grow_with_the_number_of_bookings(self):
        self.run_sweep()  # la primera pasada estampa la marca de activación del local: no cuenta

        def sweep_n(extra):
            for i in range(extra):
                self.add_booking(tlf='6000%05d' % (100 + i), email='x%d@example.com' % i)
            ReminderModel.query.delete()
            db.session.commit()
            self.redis.keys.clear()
            _, queries = self.count_queries(self.run_sweep)
            return len(queries)

        few = sweep_n(2)
        many = sweep_n(40)

        self.assertEqual(many, few)

    def test_batches_are_paged_by_key_with_a_pause_between_them(self):
        for i in range(4):
            self.add_booking(tlf='6000%05d' % (100 + i), email='x%d@example.com' % i)
        with mock.patch('globals.REMINDER_SWEEP_BATCH', 2):
            stats = self.run_sweep()

        self.assertEqual((len(self.rows()), stats.created, stats.scanned), (5, 5, 5))
        self.assertGreaterEqual(len(self.pauses), 2)
        self.assertEqual(set(self.pauses), {0.1})

    def test_the_sweep_stops_at_the_maximum_time_and_the_rest_waits_for_the_next_one(self):
        for i in range(4):
            self.add_booking(tlf='6000%05d' % (100 + i), email='x%d@example.com' % i)
        sleeper = lambda seconds: setattr(self.clock, 'now', self.clock.now + 100)  # cada pausa "dura" 100 s
        with mock.patch('globals.REMINDER_SWEEP_BATCH', 2), mock.patch.object(sw, '_sleep', sleeper):
            first = self.run_sweep()
        self.assertTrue(first.truncated)
        self.assertLess(len(self.rows()), 5)

        for _ in range(3):
            self.run_sweep()
        self.assertEqual(len(self.rows()), 5)  # nada se pierde: las que faltaban salen en las siguientes pasadas

    def test_an_error_in_one_local_does_not_stop_the_others(self):
        db.session.add(LocalReminderSettingsModel(local_id=B, enabled=True, rollout_mode='all', datetime_created=CREATED,
                                                  datetime_updated=CREATED))
        db.session.commit()
        cfg.invalidate_cache()
        self.add_booking(local_id=B, tlf='600000002', email='b@example.com')
        real = sw._candidates

        def flaky(session, local_id, *args):
            if local_id == A:
                raise RuntimeError('statement timeout')
            return real(session, local_id, *args)

        with mock.patch.object(sw, '_candidates', flaky):
            stats = self.run_sweep()

        self.assertEqual((stats.errors, len(self.rows())), (1, 1))

    def test_the_counters_go_to_the_log(self):
        with mock.patch('helpers.ReminderSweep.app_globals.log') as log:
            self.run_sweep()

        message = log.call_args.args[0]
        for counter in ('scanned=1', 'created=1', 'enqueued=1', 'queries='):
            self.assertIn(counter, message)


class TestBeat(SweepTestCase):

    def test_the_beat_entry_uses_the_configured_interval_and_the_reminders_queue(self):
        with mock.patch('globals.REMINDER_SWEEP_MINUTES', 7), mock.patch('globals.REMINDER_QUEUE', 'reminders'):
            entry = sw.beat_schedule()['reminder-sweep']

        self.assertEqual((entry['task'], entry['schedule'], entry['options']), (sw.SWEEP_TASK, 420.0, {'queue': 'reminders'}))

    def test_with_the_system_off_nothing_is_scheduled(self):
        with mock.patch('globals.REMINDER_ENABLED', False):
            self.assertEqual(sw.beat_schedule(), {})

    def test_the_task_is_registered_under_the_scheduled_name_and_enqueues_the_send_task(self):
        from celery_app import tasks
        self.assertEqual(tasks.reminder_sweep.name, sw.SWEEP_TASK)

        with mock.patch.object(tasks.send_reminder_task, 'apply_async') as apply_async, \
                mock.patch.object(tasks, 'sweep', lambda enqueue, _uuid=None: sw.sweep(enqueue, now=NOW, _uuid=_uuid)):
            result = tasks.reminder_sweep.run()

        self.assertIn('created=1', result)
        self.assertEqual(apply_async.call_args.kwargs, {'args': [ReminderModel.query.one().id], 'queue': 'reminders'})
