"""Controlador de consentimiento y bajas (F1.4): normalización de email, cliente por teléfono, consentimiento con copia
del texto y bloqueo de email. BD de test (SQLite en memoria)."""
import datetime
from unittest import mock

from sqlalchemy.exc import IntegrityError

from db import db
from helpers import ReminderConsentController as rcc
from models.blocked_email import BlockedEmailModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import DEFAULT_CONSENT_TEXT, LocalReminderSettingsModel
from models.reminder_consent import ReminderConsentModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
NOW = datetime.datetime(2030, 6, 1, 10, 0)


class ConsentControllerTestCase(DbTestCase):
    system_enabled = True

    def setUp(self):
        patcher = mock.patch('globals.REMINDER_ENABLED', self.system_enabled)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def seed(self):
        super().seed()
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid',
                                      password='x'))
        db.session.commit()

    def booking(self, tlf='600000000', email='ana@example.com'):
        booking = BookingModel(datetime_init=datetime.datetime(2030, 6, 11, 12, 0),
                               datetime_end=datetime.datetime(2030, 6, 11, 13, 0), status_id=2, client_tlf=tlf,
                               client_email=email, datetime_created=NOW, datetime_updated=NOW)
        db.session.add(booking)
        db.session.commit()
        return booking

    def settings(self, local_id=A, **fields):
        db.session.add(LocalReminderSettingsModel(local_id=local_id, datetime_created=NOW, datetime_updated=NOW,
                                                  **fields))
        db.session.commit()


class TestEmailNormalization(ConsentControllerTestCase):

    def test_trims_and_lowercases(self):
        self.assertEqual(rcc.normalize_email('  Ana@Example.COM '), 'ana@example.com')

    def test_invalid_values(self):
        for value in (None, '', '  ', 'no-at-sign', '@example.com', 'ana@', 'ana@localhost', 'a na@example.com'):
            self.assertIsNone(rcc.normalize_email(value), repr(value))


class TestPublicInfo(ConsentControllerTestCase):

    def test_no_settings_means_off_with_the_default_text(self):
        self.assertEqual(rcc.public_reminder_info(A), {'reminders_enabled': False, 'consent_text': DEFAULT_CONSENT_TEXT})

    def test_each_local_has_its_own_settings(self):
        self.settings(A, enabled=True, consent_text='Texto A')

        self.assertEqual(rcc.public_reminder_info(A), {'reminders_enabled': True, 'consent_text': 'Texto A'})
        self.assertFalse(rcc.public_reminder_info(B)['reminders_enabled'])


class TestResolveClient(ConsentControllerTestCase):

    def test_creates_then_reuses(self):
        first = rcc.resolve_client(A, '34600000000')
        second = rcc.resolve_client(A, '34600000000')

        self.assertEqual(first.id, second.id)
        self.assertEqual(ClientModel.query.count(), 1)

    def test_same_phone_in_two_locals_is_two_clients(self):
        self.assertNotEqual(rcc.resolve_client(A, '34600000000').id, rcc.resolve_client(B, '34600000000').id)

    def test_survives_a_concurrent_creation(self):
        real = rcc.addAndCommit

        def racing(*models, **kwargs):
            db.session.add(ClientModel(local_id=A, phone_norm='34600000000', datetime_created=NOW))
            db.session.commit()
            return real(*models, **kwargs)

        with mock.patch.object(rcc, 'addAndCommit', racing):
            client = rcc.resolve_client(A, '34600000000')

        self.assertEqual((ClientModel.query.count(), client.phone_norm), (1, '34600000000'))

    def test_gives_up_loudly_after_the_retries(self):
        with mock.patch.object(rcc, 'addAndCommit', side_effect=IntegrityError('x', {}, Exception())):
            with self.assertRaises(RuntimeError):
                rcc.resolve_client(A, '34600000000')


class TestRecordConsent(ConsentControllerTestCase):

    def test_stores_the_decision_with_the_default_text(self):
        booking = self.booking()

        consent = rcc.record_consent(booking, A, True)

        self.assertEqual((consent.accepted, consent.consent_text), (True, DEFAULT_CONSENT_TEXT))

    def test_stores_a_copy_of_the_configured_text(self):
        self.settings(A, consent_text='Texto A')
        booking = self.booking()

        rcc.record_consent(booking, A, False)
        LocalReminderSettingsModel.query.update({'consent_text': 'Cambiado'})
        db.session.commit()

        consent = ReminderConsentModel.query.one()
        self.assertEqual((consent.accepted, consent.consent_text), (False, 'Texto A'))

    def test_is_idempotent_and_keeps_the_first_decision(self):
        booking = self.booking()
        rcc.record_consent(booking, A, True)

        rcc.record_consent(booking, A, False)

        self.assertEqual([c.accepted for c in ReminderConsentModel.query], [True])


class TestRegisterBookingReminderData(ConsentControllerTestCase):

    def test_links_the_client_and_records_the_decision(self):
        booking = self.booking('600 000 000')

        rcc.register_booking_reminder_data(booking, A, True)

        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, booking.id).client_id, ClientModel.query.one().id)
        self.assertIs(ReminderConsentModel.query.one().accepted, True)

    def test_without_opt_in_only_the_client_is_linked(self):
        booking = self.booking()

        rcc.register_booking_reminder_data(booking, A, None)

        self.assertEqual((ClientModel.query.count(), ReminderConsentModel.query.count()), (1, 0))

    def test_unusable_phone_records_the_decision_without_client(self):
        booking = self.booking('912345678')

        rcc.register_booking_reminder_data(booking, A, True)

        self.assertEqual((ClientModel.query.count(), ReminderConsentModel.query.count()), (0, 1))

    def test_a_client_error_is_logged_and_does_not_lose_the_consent(self):
        booking = self.booking()

        with mock.patch.object(rcc, 'resolve_client', side_effect=RuntimeError('boom')), \
                mock.patch.object(rcc, 'log') as log:
            rcc.register_booking_reminder_data(booking, A, True)  # no lanza

        self.assertEqual(log.call_args.kwargs['level'], 'ERROR')
        self.assertEqual((ClientModel.query.count(), ReminderConsentModel.query.count()), (0, 1))

    def test_a_consent_error_is_logged_and_never_raised(self):
        booking = self.booking()

        with mock.patch.object(rcc, 'record_consent', side_effect=RuntimeError('boom')), \
                mock.patch.object(rcc, 'log') as log:
            rcc.register_booking_reminder_data(booking, A, True)

        self.assertEqual(log.call_args.kwargs['level'], 'ERROR')


class TestBlockEmail(ConsentControllerTestCase):

    def test_blocks_normalized_and_reports_creation(self):
        self.assertTrue(rcc.block_email(A, ' Ana@Example.com '))

        blocked = BlockedEmailModel.query.one()
        self.assertEqual((blocked.local_id, blocked.email_norm, blocked.source), (A, 'ana@example.com', 'unsubscribe'))

    def test_is_idempotent(self):
        rcc.block_email(A, 'ana@example.com')

        self.assertFalse(rcc.block_email(A, 'ANA@example.com'))
        self.assertEqual(BlockedEmailModel.query.count(), 1)

    def test_is_per_local(self):
        rcc.block_email(A, 'ana@example.com')

        self.assertTrue(rcc.is_email_blocked(A, 'Ana@example.com'))
        self.assertFalse(rcc.is_email_blocked(B, 'ana@example.com'))

    def test_a_concurrent_block_counts_as_already_blocked(self):
        with mock.patch.object(rcc, 'is_email_blocked', return_value=False), \
                mock.patch.object(rcc, 'addAndCommit', side_effect=IntegrityError('x', {}, Exception())):
            self.assertFalse(rcc.block_email(A, 'ana@example.com'))

    def test_invalid_email_is_rejected(self):
        with self.assertRaises(ValueError):
            rcc.block_email(A, 'nonsense')
        self.assertFalse(rcc.is_email_blocked(A, None))


class TestSystemSwitchOff(ConsentControllerTestCase):
    """Con `REMINDER_ENABLED` apagado (el secundario) el consentimiento se capta igual: ese interruptor gobierna el envío."""
    system_enabled = False

    def test_public_info_follows_the_local_setting_not_the_server_switch(self):
        self.settings(A, enabled=True, consent_text='Texto A')
        self.settings(B, enabled=False, consent_text='Texto B')

        self.assertEqual(rcc.public_reminder_info(A), {'reminders_enabled': True, 'consent_text': 'Texto A'})
        self.assertEqual(rcc.public_reminder_info(B), {'reminders_enabled': False, 'consent_text': 'Texto B'})

    def test_the_consent_is_recorded_and_the_client_is_linked(self):
        self.settings(A, enabled=True, consent_text='Texto A')
        booking = self.booking()

        rcc.register_booking_reminder_data(booking, A, True)

        consent = ReminderConsentModel.query.one()
        self.assertEqual((ClientModel.query.count(), consent.accepted, consent.consent_text), (1, True, 'Texto A'))
        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, booking.id).client_id, ClientModel.query.one().id)

    def test_without_the_field_nothing_is_recorded_but_the_client_is_linked(self):
        booking = self.booking()

        rcc.register_booking_reminder_data(booking, A, None)

        self.assertEqual((ClientModel.query.count(), ReminderConsentModel.query.count()), (1, 0))

    def test_the_client_link_is_always_kept_up_to_date(self):
        booking = self.booking('600000000')
        rcc.sync_booking_client(booking, A)

        booking.client_tlf = '611111111'
        db.session.commit()
        rcc.sync_booking_client(booking, A)

        db.session.expire_all()
        self.assertEqual(ClientModel.query.get(db.session.get(BookingModel, booking.id).client_id).phone_norm, '34611111111')


class TestSyncBookingClient(ConsentControllerTestCase):

    def reload(self, booking):
        db.session.expire_all()
        return db.session.get(BookingModel, booking.id)

    def test_links_a_booking_without_client(self):
        booking = self.booking('600000000')

        rcc.sync_booking_client(booking, A)

        self.assertEqual(self.reload(booking).client_id, ClientModel.query.one().id)

    def test_a_new_phone_moves_the_booking_to_another_client(self):
        booking = self.booking('600000000')
        rcc.sync_booking_client(booking, A)
        first = self.reload(booking).client_id

        booking.client_tlf = '611 111 111'
        db.session.commit()
        rcc.sync_booking_client(booking, A)

        second = self.reload(booking).client_id
        self.assertNotEqual(first, second)
        self.assertEqual({c.phone_norm for c in ClientModel.query}, {'34600000000', '34611111111'})  # el viejo no se borra

    def test_the_same_phone_in_another_format_changes_nothing(self):
        booking = self.booking('600000000')
        rcc.sync_booking_client(booking, A)
        before = self.reload(booking)
        stamp = before.datetime_updated

        booking.client_tlf = '+34 600 000 000'
        rcc.sync_booking_client(booking, A)

        self.assertEqual(self.reload(booking).datetime_updated, stamp)  # sin escritura
        self.assertEqual(ClientModel.query.count(), 1)

    def test_a_phone_that_is_no_longer_usable_unlinks_the_booking(self):
        booking = self.booking('600000000')
        rcc.sync_booking_client(booking, A)

        booking.client_tlf = '912345678'
        db.session.commit()
        rcc.sync_booking_client(booking, A)

        self.assertIsNone(self.reload(booking).client_id)

    def test_the_new_phone_reuses_an_existing_client(self):
        other = rcc.resolve_client(A, '34611111111')
        booking = self.booking('600000000')
        rcc.sync_booking_client(booking, A)

        booking.client_tlf = '611111111'
        db.session.commit()
        rcc.sync_booking_client(booking, A)

        self.assertEqual(self.reload(booking).client_id, other.id)
        self.assertEqual(ClientModel.query.count(), 2)

    def test_the_consent_of_the_booking_stays_with_the_booking(self):
        booking = self.booking('600000000')
        rcc.register_booking_reminder_data(booking, A, True)

        booking.client_tlf = '611111111'
        db.session.commit()
        rcc.sync_booking_client(booking, A)

        self.assertEqual(ReminderConsentModel.query.filter_by(booking_id=booking.id).one().accepted, True)

    def test_errors_are_logged_and_never_raised(self):
        booking = self.booking('600000000')

        with mock.patch.object(rcc, 'resolve_client', side_effect=RuntimeError('boom')), \
                mock.patch.object(rcc, 'log') as log:
            rcc.sync_booking_client(booking, A)

        self.assertEqual(log.call_args.kwargs['level'], 'ERROR')
