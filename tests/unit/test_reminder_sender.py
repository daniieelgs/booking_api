"""Envío del recordatorio (F1.7): comprobaciones previas sin gastar intento, claim, revalidación con los datos de ahora, envío,
cierre (sent / reintento con espera lineal / abandono) y que nunca se reenvía. BD de test (SQLite); el correo se simula."""
import datetime
from unittest import mock

from db import db
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from helpers import ReminderSender as sender
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderQuietHoursModel, LocalReminderSettingsModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

A = 'a' * 32
NOW = datetime.datetime(2030, 6, 1, 8, 0)  # UTC; son las 10:00 en Madrid
START = datetime.datetime(2030, 6, 2, 12, 0)  # hora local de la cita (10:00 UTC), 26 h después
CREATED = datetime.datetime(2030, 5, 20, 9, 0)  # UTC
LINK = 'https://example.com/baja/aaaa/{booking_token}'
MIN = datetime.timedelta(minutes=1)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class SenderTestCase(DbTestCase):
    mail_result = True

    def setUp(self):
        self.mail = mock.Mock(return_value=self.mail_result)
        for patcher in (mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 0),
                        mock.patch('globals.REMINDER_RETRY_MINUTES', 15), mock.patch('globals.REMINDER_MAX_ATTEMPTS', 3),
                        mock.patch('globals.REMINDER_CLAIM_TTL', 600), mock.patch.object(cfg, '_clock', Clock()),
                        mock.patch.object(sender, 'send_reminder_booking_mail', self.mail),
                        mock.patch.object(sender, 'generateTokens', return_value='tok123')):
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg.invalidate_cache()
        self.addCleanup(cfg.invalidate_cache)
        super().setUp()

    def seed(self):
        super().seed()
        db.session.add(LocalModel(id=A, name='L', tlf='600000000', email='a@example.com', location='Europe/Madrid',
                                  password='x'))
        group = WorkGroupModel(name='G', local_id=A)
        worker = WorkerModel(name='W')
        db.session.add_all([group, worker])
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
        self.worker_id = worker.id
        db.session.add(LocalReminderSettingsModel(local_id=A, enabled=True, rollout_mode='all', unsubscribe_link=LINK,
                                                  datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        self.client_row = ClientModel(local_id=A, phone_norm='34600000000', datetime_created=CREATED)
        db.session.add(self.client_row)
        db.session.commit()
        self.booking = self.add_booking()
        self.add_consent(self.booking, True)
        self.reminder = rcl.create_reminder(self.booking.id, START, 'email', NOW, now=NOW)

    def add_booking(self, tlf='600000000', email='ana@example.com', created=CREATED, status_id=2, start=START):
        booking = BookingModel(datetime_init=start, datetime_end=start + datetime.timedelta(hours=1), status_id=status_id,
                               client_tlf=tlf, client_email=email, worker_id=self.worker_id, client_id=self.client_row.id,
                               datetime_created=created, datetime_updated=created)
        db.session.add(booking)
        db.session.commit()
        return booking

    def add_consent(self, booking, accepted, text='Texto'):
        db.session.add(ReminderConsentModel(booking_id=booking.id, accepted=accepted, consent_text=text,
                                            datetime_created=CREATED))
        db.session.commit()

    def run_send(self, now=NOW, reminder=None):
        return sender.send_reminder((reminder or self.reminder).id, now=now)

    def row(self, reminder=None):
        db.session.expire_all()
        return db.session.get(ReminderModel, (reminder or self.reminder).id)

    def update_booking(self, **fields):
        BookingModel.query.filter_by(id=self.booking.id).update(fields)
        db.session.commit()

    def update_settings(self, **fields):
        LocalReminderSettingsModel.query.filter_by(local_id=A).update(fields)
        db.session.commit()


class TestSending(SenderTestCase):

    def test_a_valid_reminder_is_sent_once_and_closed(self):
        self.assertEqual(self.run_send(), 'sent')

        row = self.row()
        self.assertEqual((row.status, row.attempts), ('sent', 1))
        self.assertEqual(self.mail.call_count, 1)

    def test_the_mail_gets_the_booking_token_and_the_unsubscribe_link_of_the_local(self):
        self.run_send()

        args = self.mail.call_args.args
        self.assertEqual((args[0].id, args[1].id, args[2], args[3]), (A, self.booking.id, 'tok123', LINK))

    def test_the_token_is_for_the_booking_of_the_local_with_the_user_role(self):
        with mock.patch.object(sender, 'generateTokens', return_value='t') as tokens:
            self.run_send()

        self.assertEqual(tokens.call_args.args[:2], (self.booking.id, A))
        self.assertEqual(tokens.call_args.kwargs['user_role'], 'U')
        self.assertIsNotNone(tokens.call_args.kwargs['expire_refresh'])

    def test_a_second_run_never_sends_again(self):
        self.run_send()

        for later in (NOW + MIN, NOW + 24 * 60 * MIN):
            self.assertEqual(self.run_send(now=later), 'not_pending')
        self.assertEqual(self.mail.call_count, 1)

    def test_two_deliveries_of_the_task_send_once(self):
        results = [self.run_send(), self.run_send()]

        self.assertEqual(results, ['sent', 'not_pending'])
        self.assertEqual(self.mail.call_count, 1)

    def test_a_row_claimed_by_someone_else_is_not_sent_here(self):
        rcl.claim(self.reminder.id, now=NOW)

        self.assertEqual(self.run_send(), 'not_pending')
        self.assertEqual(self.mail.call_count, 0)

    def test_a_row_that_is_not_due_yet_is_left_alone(self):
        later = rcl.create_reminder(self.add_booking().id, START, 'email', NOW + 10 * MIN, now=NOW)

        self.assertEqual(self.run_send(now=NOW, reminder=later), 'not_claimed')
        self.assertEqual((self.row(later).status, self.row(later).attempts), ('pending', 0))


class TestFailureAndRetry(SenderTestCase):
    mail_result = False

    def test_a_failed_send_waits_linearly_and_is_retried_until_it_succeeds(self):
        self.assertEqual(self.run_send(), 'failed')
        row = self.row()
        self.assertEqual((row.status, row.attempts, row.next_attempt_at), ('pending', 1, NOW + 15 * MIN))

        self.assertEqual(self.run_send(now=NOW + 14 * MIN), 'not_claimed')  # aún no toca

        self.mail.return_value = True
        self.assertEqual(self.run_send(now=NOW + 15 * MIN), 'sent')
        self.assertEqual((self.row().status, self.row().attempts), ('sent', 2))
        self.assertEqual(self.run_send(now=NOW + 99 * MIN), 'not_pending')
        self.assertEqual(self.mail.call_count, 2)  # un intento fallido y uno bueno: exactamente 1 correo entregado

    def test_the_wait_grows_with_each_attempt(self):
        self.run_send()
        self.run_send(now=NOW + 15 * MIN)

        self.assertEqual(self.row().next_attempt_at, NOW + 15 * MIN + 30 * MIN)

    def test_it_is_abandoned_when_attempts_run_out(self):
        results = []
        now = NOW
        for _ in range(3):
            results.append(self.run_send(now=now))
            now += 3 * 60 * MIN  # más que cualquier espera, y la cita sigue a más de 20 h

        self.assertEqual(results, ['failed', 'failed', 'abandoned'])
        self.assertEqual(self.row().status, 'abandoned')
        self.assertEqual(self.run_send(now=now), 'not_pending')


class TestExceptions(SenderTestCase):

    def test_an_exception_while_sending_is_a_failed_attempt_not_a_crash(self):
        self.mail.side_effect = RuntimeError('smtp exploded')

        self.assertEqual(self.run_send(), 'failed')
        self.assertEqual((self.row().status, self.row().attempts), ('pending', 1))

    def test_an_exception_building_the_token_is_a_failed_attempt(self):
        with mock.patch.object(sender, 'generateTokens', side_effect=RuntimeError('no token')):
            self.assertEqual(self.run_send(), 'failed')

        self.assertEqual(self.mail.call_count, 0)
        self.assertEqual(self.row().status, 'pending')


class TestRevalidation(SenderTestCase):

    def assert_skipped(self, reason):
        self.assertEqual(self.run_send(), 'skipped:' + reason)
        self.assertEqual(self.row().status, reason)
        self.assertEqual(self.mail.call_count, 0)
        self.assertEqual(self.run_send(now=NOW + 99 * MIN), 'not_pending')  # terminal: no se reclama otra vez

    def test_a_cancelled_booking_is_skipped(self):
        self.update_booking(status_id=4)

        self.assert_skipped('cancelled')

    def test_a_pending_unconfirmed_booking_is_skipped_as_not_confirmed(self):
        self.update_booking(status_id=1)

        self.assert_skipped('cancelled')

    def test_a_moved_appointment_is_skipped(self):
        self.update_booking(datetime_init=START + datetime.timedelta(hours=3),
                            datetime_end=START + datetime.timedelta(hours=4))

        self.assert_skipped('moved')

    def test_a_booking_without_email_is_skipped(self):
        self.update_booking(client_email=None)

        self.assert_skipped('no_contact')

    def test_a_booking_that_no_longer_has_a_valid_email_is_skipped(self):
        self.update_booking(client_email='not-an-email')

        self.assert_skipped('no_contact')

    def test_a_booking_that_withdrew_consent_is_skipped(self):
        ReminderConsentModel.query.filter_by(booking_id=self.booking.id).update({'accepted': False})
        db.session.commit()

        self.assert_skipped('opted_out')

    def test_a_booking_without_any_consent_is_skipped(self):
        ReminderConsentModel.query.delete()
        db.session.commit()

        self.assert_skipped('opted_out')

    def test_a_later_refusal_of_the_client_in_another_booking_wins(self):
        later = self.add_booking(created=CREATED + datetime.timedelta(days=3), start=START + datetime.timedelta(days=5))
        self.add_consent(later, False)

        self.assert_skipped('opted_out')

    def test_an_older_refusal_is_overridden_by_a_later_acceptance(self):
        old = self.add_booking(created=CREATED - datetime.timedelta(days=30), start=START - datetime.timedelta(days=40))
        self.add_consent(old, False)

        self.assertEqual(self.run_send(), 'sent')

    def test_an_unsubscribed_email_is_skipped_whatever_its_case(self):
        db.session.add(BlockedEmailModel(local_id=A, email_norm='ana@example.com', source='unsubscribe',
                                         datetime_created=CREATED))
        self.update_booking(client_email='ANA@Example.com')

        self.assert_skipped('blocked')

    def test_the_block_of_another_local_does_not_apply(self):
        db.session.add(LocalModel(id='b' * 32, name='L2', tlf='600000000', email='b@example.com', location='Europe/Madrid',
                                  password='x'))
        db.session.commit()
        db.session.add(BlockedEmailModel(local_id='b' * 32, email_norm='ana@example.com', source='staff',
                                         datetime_created=CREATED))
        db.session.commit()

        self.assertEqual(self.run_send(), 'sent')

    def test_a_blocked_phone_does_not_stop_the_email(self):
        db.session.add(BlockedPhoneModel(local_id=A, phone_norm='34600000000', source='stop', datetime_created=CREATED))
        db.session.commit()

        self.assertEqual(self.run_send(), 'sent')  # el bloqueo del teléfono es del canal de teléfono

    def test_less_than_the_minimum_before_the_appointment_is_too_late(self):
        self.update_settings(min_minutes=60)
        close_to_start = datetime.datetime(2030, 6, 2, 9, 30)  # 11:30 Madrid, 30 min antes

        self.assertEqual(self.run_send(now=close_to_start), 'skipped:too_late')
        self.assertEqual(self.mail.call_count, 0)

    def test_exactly_the_minimum_still_sends(self):
        self.update_settings(min_minutes=60)
        exactly = datetime.datetime(2030, 6, 2, 9, 0)  # 11:00 Madrid, 60 min antes

        self.assertEqual(self.run_send(now=exactly), 'sent')

    def test_the_client_is_found_by_the_current_phone_not_by_a_stale_client_id(self):
        other = ClientModel(local_id=A, phone_norm='34611111111', datetime_created=CREATED)
        db.session.add(other)
        db.session.commit()
        stale = self.add_booking(tlf='611111111', created=CREATED + datetime.timedelta(days=2),
                                 start=START + datetime.timedelta(days=9))
        self.add_consent(stale, False)  # el "otro" cliente rechazó
        BookingModel.query.filter_by(id=stale.id).update({'client_id': other.id})
        # la reserva original cambió de teléfono al del otro cliente, pero conserva su client_id antiguo
        self.update_booking(client_tlf='611111111')

        self.assert_skipped('opted_out')

    def test_data_is_read_after_the_claim_so_a_change_in_between_is_seen(self):
        real_claim = rcl.claim

        def claim_then_cancel(*args, **kwargs):
            attempt = real_claim(*args, **kwargs)
            self.update_booking(status_id=4)  # se cancela justo entre la selección y el envío
            return attempt

        with mock.patch.object(sender.rcl, 'claim', claim_then_cancel):
            self.assertEqual(self.run_send(), 'skipped:cancelled')

        self.assertEqual(self.mail.call_count, 0)

    def test_the_token_is_only_generated_for_reminders_that_are_sent(self):
        self.update_booking(status_id=4)
        with mock.patch.object(sender, 'generateTokens') as tokens:
            self.run_send()

        tokens.assert_not_called()


class TestPreconditionsThatDoNotSpendAnAttempt(SenderTestCase):

    def assert_untouched(self, outcome):
        self.assertEqual(self.run_send(), outcome)
        row = self.row()
        self.assertEqual((row.status, row.attempts), ('pending', 0))
        self.assertEqual(self.mail.call_count, 0)

    def test_system_off(self):
        with mock.patch('globals.REMINDER_ENABLED', False):
            self.assert_untouched('off')

    def test_unknown_reminder(self):
        self.assertEqual(sender.send_reminder(999999, now=NOW), 'missing')

    def test_local_without_settings_row(self):
        LocalReminderSettingsModel.query.delete()
        db.session.commit()

        self.assert_untouched('local_off')

    def test_local_disabled(self):
        self.update_settings(enabled=False)

        self.assert_untouched('local_off')

    def test_local_with_invalid_settings_is_off(self):
        db.session.execute(db.text('PRAGMA ignore_check_constraints = ON'))
        self.update_settings(hours_before=0)
        db.session.execute(db.text('PRAGMA ignore_check_constraints = OFF'))

        with mock.patch('globals.log'):
            self.assert_untouched('local_off')

    def test_non_email_channel_is_left_for_phase_two(self):
        ReminderModel.query.filter_by(id=self.reminder.id).update({'channel': 'whatsapp'})
        db.session.commit()

        self.assert_untouched('unsupported_channel')

    def test_inside_the_quiet_hours_nothing_is_sent_and_no_attempt_is_spent(self):
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=datetime.time(21, 0), quiet_end=datetime.time(8, 0),
                                                    datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()

        self.assertEqual(self.run_send(now=datetime.datetime(2030, 6, 1, 20, 0)), 'quiet')  # 22:00 en Madrid
        self.assertEqual((self.row().status, self.row().attempts), ('pending', 0))
        self.assertEqual(self.run_send(now=datetime.datetime(2030, 6, 2, 6, 5)), 'sent')  # 08:05: ya fuera de la franja

    def test_the_quiet_hours_use_the_local_time_of_the_local(self):
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=datetime.time(21, 0), quiet_end=datetime.time(8, 0),
                                                    datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()

        self.assertEqual(self.run_send(now=datetime.datetime(2030, 6, 1, 8, 0)), 'sent')  # 08:00 UTC = 10:00 Madrid


class TestHelpers(SenderTestCase):

    def test_utc_to_local_naive_follows_the_daylight_saving_offset(self):
        self.assertEqual(sender.utc_to_local_naive(datetime.datetime(2030, 7, 1, 10, 0), 'Europe/Madrid'),
                         datetime.datetime(2030, 7, 1, 12, 0))
        self.assertEqual(sender.utc_to_local_naive(datetime.datetime(2030, 1, 1, 10, 0), 'Europe/Madrid'),
                         datetime.datetime(2030, 1, 1, 11, 0))

    def test_client_preference_is_the_latest_decision_of_the_client(self):
        self.assertEqual(sender.client_preference(self.client_row), (True, 'Texto'))
        later = self.add_booking(created=CREATED + datetime.timedelta(days=1), start=START + datetime.timedelta(days=2))
        self.add_consent(later, False, text='Otro')

        self.assertEqual(sender.client_preference(self.client_row), (False, 'Otro'))

    def test_a_client_that_never_decided_has_no_preference(self):
        ReminderConsentModel.query.delete()
        db.session.commit()

        self.assertEqual(sender.client_preference(self.client_row), (None, None))
        self.assertEqual(sender.client_preference(None), (None, None))
