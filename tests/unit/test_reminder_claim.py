"""Idempotencia y claim de los recordatorios (F1.6): UNIQUE, claim atómico, transiciones guardadas por intento, espera lineal,
caducidad del claim, cambio de canal y de hora. BD de test (SQLite en memoria); la prueba de concurrencia real (cien hilos
sobre MariaDB) está en tests/integration/services/test_reminder_claim_concurrency.py."""
import datetime
from unittest import mock

from db import db
from helpers import ReminderClaim as rcl
from models.booking import BookingModel
from models.local import LocalModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_TERMINAL_SKIPPED
from tests.unit.db_support import DbTestCase

T0 = datetime.datetime(2030, 6, 1, 8, 0)  # "ahora" de los tests (UTC naive)
START = datetime.datetime(2030, 6, 2, 12, 0)
MIN = datetime.timedelta(minutes=1)


class ClaimTestCase(DbTestCase):
    retry_minutes = 15
    max_attempts = 3
    claim_ttl = 600

    def setUp(self):
        for patcher in (mock.patch('globals.REMINDER_RETRY_MINUTES', self.retry_minutes),
                        mock.patch('globals.REMINDER_MAX_ATTEMPTS', self.max_attempts),
                        mock.patch('globals.REMINDER_CLAIM_TTL', self.claim_ttl)):
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def seed(self):
        super().seed()
        db.session.add(LocalModel(id='a' * 32, name='L', tlf='600000000', email='a@example.com', location='Europe/Madrid',
                                  password='x'))
        db.session.commit()
        self.booking = self.add_booking()

    def add_booking(self):
        booking = BookingModel(datetime_init=START, datetime_end=START + datetime.timedelta(hours=1), status_id=2,
                               datetime_created=T0, datetime_updated=T0)
        db.session.add(booking)
        db.session.commit()
        return booking

    def create(self, booking=None, start=START, channel='email', due=T0, **kw):
        return rcl.create_reminder((booking or self.booking).id, start, channel, due, now=T0, **kw)

    def row(self, reminder):
        db.session.expire_all()
        return db.session.get(ReminderModel, reminder.id)

    def claimed(self, due=T0, now=T0):
        reminder = self.create(due=due)
        return reminder, rcl.claim(reminder.id, now=now)


class TestCreate(ClaimTestCase):

    def test_creates_a_pending_row_with_no_attempts(self):
        reminder = self.create()

        row = self.row(reminder)
        self.assertEqual((row.status, row.attempts, row.channel, row.appointment_start, row.next_attempt_at),
                         ('pending', 0, 'email', START, T0))
        self.assertEqual((row.datetime_created, row.datetime_updated), (T0, T0))

    def test_the_same_booking_and_appointment_gives_no_new_row(self):
        first = self.create()

        self.assertIsNone(self.create())
        self.assertIsNone(self.create())
        self.assertEqual(ReminderModel.query.count(), 1)
        self.assertEqual(self.row(first).status, 'pending')

    def test_another_appointment_time_of_the_same_booking_gets_its_own_row(self):
        self.create()

        other = self.create(start=START + datetime.timedelta(hours=4))

        self.assertIsNotNone(other)
        self.assertEqual(ReminderModel.query.count(), 2)

    def test_two_channels_for_the_same_booking_and_time_are_impossible(self):
        email = self.create(channel='email')

        self.assertIsNone(self.create(channel='whatsapp'))
        self.assertEqual((ReminderModel.query.count(), self.row(email).channel), (1, 'email'))

    def test_two_bookings_do_not_collide(self):
        self.create()

        self.assertIsNotNone(self.create(booking=self.add_booking()))

    def test_an_error_that_is_not_the_unique_is_not_hidden(self):
        db.session.execute(db.text('PRAGMA foreign_keys = ON'))

        with self.assertRaises(Exception):
            self.create(channel='carrier-pigeon')  # canal que no existe en el catálogo


class TestClaim(ClaimTestCase):

    def test_the_first_claim_wins_with_attempt_one(self):
        reminder, attempt = self.claimed()

        row = self.row(reminder)
        self.assertEqual((attempt, row.status, row.attempts), (1, 'sending', 1))
        self.assertEqual(row.next_attempt_at, T0 + datetime.timedelta(seconds=600))  # caducidad del claim

    def test_only_one_of_many_claims_wins(self):
        reminder = self.create()

        results = [rcl.claim(reminder.id, now=T0) for _ in range(100)]

        self.assertEqual(results.count(1), 1)
        self.assertEqual(results.count(None), 99)
        self.assertEqual(self.row(reminder).attempts, 1)

    def test_a_row_that_is_not_due_yet_cannot_be_claimed(self):
        reminder = self.create(due=T0 + 10 * MIN)

        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 9 * MIN))
        self.assertEqual(rcl.claim(reminder.id, now=T0 + 10 * MIN), 1)  # justo a su hora ya vale

    def test_unknown_row(self):
        self.assertIsNone(rcl.claim(999999, now=T0))

    def test_a_sent_row_is_never_claimed_again(self):
        reminder, attempt = self.claimed()
        rcl.mark_sent(reminder.id, attempt, now=T0)

        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 365 * 24 * 60 * MIN))
        self.assertEqual(self.row(reminder).status, 'sent')

    def test_terminal_rows_are_never_claimed(self):
        for status in REMINDER_TERMINAL_SKIPPED:
            reminder = self.create(booking=self.add_booking())
            ReminderModel.query.filter_by(id=reminder.id).update({'status': status})
            db.session.commit()

            self.assertIsNone(rcl.claim(reminder.id, now=T0 + 99 * MIN), status)

    def test_a_row_being_sent_cannot_be_claimed_by_someone_else(self):
        reminder, _ = self.claimed()

        self.assertIsNone(rcl.claim(reminder.id, now=T0 + MIN))

    def test_the_claim_can_change_the_channel_in_the_same_update(self):
        reminder = self.create(channel='email')

        rcl.claim(reminder.id, channel='whatsapp', now=T0)

        self.assertEqual(self.row(reminder).channel, 'whatsapp')

    def test_a_lost_claim_does_not_change_the_channel(self):
        reminder, _ = self.claimed()

        self.assertIsNone(rcl.claim(reminder.id, channel='whatsapp', now=T0))

        self.assertEqual(self.row(reminder).channel, 'email')

    def test_a_sent_row_keeps_its_channel_even_if_the_local_changes_channel(self):
        reminder, attempt = self.claimed()
        rcl.mark_sent(reminder.id, attempt, now=T0)

        self.assertIsNone(rcl.claim(reminder.id, channel='whatsapp', now=T0 + 99 * MIN))
        self.assertFalse(rcl.set_channel(reminder.id, 'whatsapp', now=T0 + 99 * MIN))

        self.assertEqual(self.row(reminder).channel, 'email')

    def test_claim_moments_are_utc_instants_not_local_time(self):
        reminder = self.create()

        rcl.claim(reminder.id, now=datetime.datetime(2030, 6, 1, 23, 30))

        self.assertEqual(self.row(reminder).datetime_updated, datetime.datetime(2030, 6, 1, 23, 30))


class TestSetChannel(ClaimTestCase):

    def test_changes_only_a_pending_row(self):
        reminder = self.create()

        self.assertTrue(rcl.set_channel(reminder.id, 'whatsapp', now=T0 + MIN))

        row = self.row(reminder)
        self.assertEqual((row.channel, row.status, row.datetime_updated), ('whatsapp', 'pending', T0 + MIN))

    def test_does_not_touch_a_row_being_sent(self):
        reminder, _ = self.claimed()

        self.assertFalse(rcl.set_channel(reminder.id, 'whatsapp', now=T0))
        self.assertEqual(self.row(reminder).channel, 'email')

    def test_it_never_creates_a_second_row(self):
        reminder = self.create()

        rcl.set_channel(reminder.id, 'whatsapp')

        self.assertEqual(ReminderModel.query.count(), 1)


class TestMarkSent(ClaimTestCase):

    def test_sent_is_definitive_and_records_the_moment(self):
        reminder, attempt = self.claimed()

        self.assertTrue(rcl.mark_sent(reminder.id, attempt, now=T0 + 3 * MIN))

        row = self.row(reminder)
        self.assertEqual((row.status, row.datetime_updated), ('sent', T0 + 3 * MIN))

    def test_a_sent_row_cannot_be_closed_again_or_failed(self):
        reminder, attempt = self.claimed()
        rcl.mark_sent(reminder.id, attempt, now=T0)

        self.assertFalse(rcl.mark_sent(reminder.id, attempt, now=T0))
        self.assertIsNone(rcl.mark_failed(reminder.id, attempt, now=T0))
        self.assertFalse(rcl.mark_skipped(reminder.id, attempt, 'cancelled', now=T0))
        self.assertEqual(self.row(reminder).status, 'sent')

    def test_cannot_close_a_row_that_was_never_claimed(self):
        reminder = self.create()

        self.assertFalse(rcl.mark_sent(reminder.id, 1, now=T0))
        self.assertEqual(self.row(reminder).status, 'pending')

    def test_a_worker_whose_claim_was_taken_over_cannot_close_the_row(self):
        reminder, first_attempt = self.claimed()
        later = T0 + 20 * MIN  # el claim del primero caducó (TTL 10 min)
        rcl.recover_expired_claims(now=later)
        second_attempt = rcl.claim(reminder.id, now=later + 60 * MIN)

        self.assertEqual((first_attempt, second_attempt), (1, 2))
        self.assertFalse(rcl.mark_sent(reminder.id, first_attempt, now=later + 61 * MIN))  # el zombi no cierra
        self.assertEqual(self.row(reminder).status, 'sending')
        self.assertTrue(rcl.mark_sent(reminder.id, second_attempt, now=later + 61 * MIN))


class TestMarkFailed(ClaimTestCase):

    def test_a_failure_returns_to_pending_with_a_linear_wait(self):
        reminder = self.create()
        now = T0
        for attempt, wait in ((1, 15), (2, 30)):
            self.assertEqual(rcl.claim(reminder.id, now=now), attempt)

            self.assertEqual(rcl.mark_failed(reminder.id, attempt, now=now), 'pending')

            row = self.row(reminder)
            self.assertEqual((row.status, row.attempts, row.next_attempt_at), ('pending', attempt, now + wait * MIN))
            now = row.next_attempt_at

    def test_the_row_is_not_claimable_before_its_wait_ends(self):
        reminder, attempt = self.claimed()
        rcl.mark_failed(reminder.id, attempt, now=T0)

        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 14 * MIN))
        self.assertEqual(rcl.claim(reminder.id, now=T0 + 15 * MIN), 2)

    def test_runs_out_of_attempts_and_is_abandoned(self):
        reminder = self.create()
        now = T0
        results = []
        for _ in range(self.max_attempts):
            attempt = rcl.claim(reminder.id, now=now)
            results.append(rcl.mark_failed(reminder.id, attempt, now=now))
            now += 24 * 60 * MIN

        self.assertEqual(results, ['pending', 'pending', 'abandoned'])
        self.assertEqual(self.row(reminder).status, 'abandoned')
        self.assertIsNone(rcl.claim(reminder.id, now=now + 99 * 24 * 60 * MIN))  # abandonado: no se reclama

    def test_the_wait_scales_with_the_configured_minutes(self):
        with mock.patch('globals.REMINDER_RETRY_MINUTES', 5):
            self.assertEqual([rcl.retry_delay(n) for n in (1, 2, 3)], [5 * MIN, 10 * MIN, 15 * MIN])

    def test_wrong_attempt_changes_nothing(self):
        reminder, attempt = self.claimed()

        self.assertIsNone(rcl.mark_failed(reminder.id, attempt + 1, now=T0))
        self.assertEqual(self.row(reminder).status, 'sending')


class TestSkip(ClaimTestCase):

    def test_every_terminal_reason_closes_the_row(self):
        for reason in REMINDER_TERMINAL_SKIPPED:
            reminder = self.create(booking=self.add_booking())
            attempt = rcl.claim(reminder.id, now=T0)

            self.assertTrue(rcl.mark_skipped(reminder.id, attempt, reason, now=T0 + MIN), reason)

            row = self.row(reminder)
            self.assertEqual((row.status, row.datetime_updated), (reason, T0 + MIN))

    def test_an_unknown_reason_is_rejected(self):
        reminder, attempt = self.claimed()

        for reason in ('sent', 'pending', 'sending', 'failed', 'nonsense'):
            with self.assertRaises(ValueError):
                rcl.mark_skipped(reminder.id, attempt, reason)
        self.assertEqual(self.row(reminder).status, 'sending')

    def test_a_skipped_row_is_not_claimed_again(self):
        reminder, attempt = self.claimed()
        rcl.mark_skipped(reminder.id, attempt, 'opted_out', now=T0)

        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 99 * MIN))


class TestSkipPending(ClaimTestCase):

    def test_a_changed_appointment_retires_the_old_row_and_the_new_time_has_its_own(self):
        old = self.create()
        new_start = START + datetime.timedelta(hours=3)

        retired = rcl.skip_pending(self.booking.id, 'moved', keep_start=new_start, now=T0 + MIN)
        new = self.create(start=new_start)

        self.assertEqual(retired, 1)
        self.assertEqual((self.row(old).status, self.row(new).status), ('moved', 'pending'))
        self.assertIsNotNone(new)

    def test_the_row_of_the_current_time_is_kept(self):
        current = self.create()

        self.assertEqual(rcl.skip_pending(self.booking.id, 'moved', keep_start=START), 0)
        self.assertEqual(self.row(current).status, 'pending')

    def test_a_cancelled_booking_retires_its_pending_rows(self):
        first = self.create()
        second = self.create(start=START + datetime.timedelta(hours=1))

        self.assertEqual(rcl.skip_pending(self.booking.id, 'cancelled'), 2)
        self.assertEqual((self.row(first).status, self.row(second).status), ('cancelled', 'cancelled'))

    def test_rows_being_sent_or_already_sent_are_left_alone(self):
        sending, _ = self.claimed()
        sent = self.create(start=START + datetime.timedelta(hours=1))
        attempt = rcl.claim(sent.id, now=T0)
        rcl.mark_sent(sent.id, attempt, now=T0)

        self.assertEqual(rcl.skip_pending(self.booking.id, 'cancelled'), 0)
        self.assertEqual((self.row(sending).status, self.row(sent).status), ('sending', 'sent'))

    def test_other_bookings_are_untouched(self):
        mine = self.create()
        other = self.create(booking=self.add_booking())

        rcl.skip_pending(self.booking.id, 'cancelled')

        self.assertEqual((self.row(mine).status, self.row(other).status), ('cancelled', 'pending'))

    def test_invalid_reason(self):
        with self.assertRaises(ValueError):
            rcl.skip_pending(self.booking.id, 'sent')


class TestRecoverExpiredClaims(ClaimTestCase):

    def test_an_expired_claim_returns_to_pending_with_the_wait_of_its_attempt(self):
        reminder, _ = self.claimed()
        now = T0 + 11 * MIN  # TTL de 10 min vencido

        self.assertEqual(rcl.recover_expired_claims(now=now), 1)

        row = self.row(reminder)
        self.assertEqual((row.status, row.attempts, row.next_attempt_at), ('pending', 1, now + 15 * MIN))

    def test_a_claim_that_has_not_expired_is_not_touched(self):
        reminder, _ = self.claimed()

        self.assertEqual(rcl.recover_expired_claims(now=T0 + 9 * MIN), 0)
        self.assertEqual(self.row(reminder).status, 'sending')

    def test_the_rescued_row_is_retried_by_the_next_sweep(self):
        reminder, _ = self.claimed()
        now = T0 + 11 * MIN
        rcl.recover_expired_claims(now=now)

        self.assertEqual(rcl.claim(reminder.id, now=now + 15 * MIN), 2)

    def test_a_row_that_spent_all_its_attempts_is_abandoned_instead(self):
        reminder = self.create()
        ReminderModel.query.filter_by(id=reminder.id).update(
            {'status': 'sending', 'attempts': self.max_attempts, 'next_attempt_at': T0})
        db.session.commit()

        self.assertEqual(rcl.recover_expired_claims(now=T0 + MIN), 1)
        self.assertEqual(self.row(reminder).status, 'abandoned')

    def test_other_states_are_ignored_and_the_batch_is_bounded(self):
        for i in range(5):
            booking = self.add_booking()
            reminder = self.create(booking=booking)
            rcl.claim(reminder.id, now=T0)
        pending = self.create(start=START + datetime.timedelta(hours=9))

        self.assertEqual(rcl.recover_expired_claims(now=T0 + 99 * MIN, limit=3), 3)
        self.assertEqual(rcl.recover_expired_claims(now=T0 + 99 * MIN, limit=3), 2)
        self.assertEqual(self.row(pending).status, 'pending')

    def test_recovering_twice_is_harmless(self):
        reminder, _ = self.claimed()
        rcl.recover_expired_claims(now=T0 + 11 * MIN)

        self.assertEqual(rcl.recover_expired_claims(now=T0 + 11 * MIN), 0)
        self.assertEqual(self.row(reminder).attempts, 1)


class TestWholeFlow(ClaimTestCase):

    def test_create_fail_retry_send_and_never_again(self):
        reminder = self.create()

        first = rcl.claim(reminder.id, now=T0)
        rcl.mark_failed(reminder.id, first, now=T0 + MIN)
        second = rcl.claim(reminder.id, now=T0 + 16 * MIN)
        rcl.mark_sent(reminder.id, second, now=T0 + 17 * MIN)

        row = self.row(reminder)
        self.assertEqual((first, second, row.status, row.attempts), (1, 2, 'sent', 2))
        self.assertIsNone(self.create())  # volver a barrer no crea otra
        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 400 * 24 * 60 * MIN))

    def test_a_crash_after_claiming_is_retried_and_sent_once_by_the_state_machine(self):
        reminder = self.create()
        rcl.claim(reminder.id, now=T0)  # el worker muere aquí
        rcl.recover_expired_claims(now=T0 + 11 * MIN)
        attempt = rcl.claim(reminder.id, now=T0 + 30 * MIN)
        rcl.mark_sent(reminder.id, attempt, now=T0 + 31 * MIN)

        self.assertEqual(self.row(reminder).status, 'sent')
        self.assertIsNone(rcl.claim(reminder.id, now=T0 + 99 * 60 * MIN))

    def test_defaults_come_from_the_system_constants(self):
        with mock.patch('globals.REMINDER_CLAIM_TTL', 42), mock.patch('globals.REMINDER_MAX_ATTEMPTS', 7):
            self.assertEqual((rcl.claim_ttl(), rcl.max_attempts()), (datetime.timedelta(seconds=42), 7))
