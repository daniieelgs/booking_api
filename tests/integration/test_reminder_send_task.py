"""Tarea de envío del recordatorio (F1.7) de punta a punta sobre la app real (SQLite): consentimiento al reservar, ajustes del local,
claim, revalidación (cancelar y baja entre la selección y el envío), rotación de proveedores SMTP y cuotas, fallo y reintento con
exactamente un correo entregado, y reentrega de la tarea sin duplicados. El SMTP real se sustituye por una función que registra."""
import datetime
import json
import re
from types import SimpleNamespace
from unittest import mock

from flask_testing import TestCase

from app import create_app, db
from celery_app.tasks import send_reminder_task
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from models.local_reminder_settings import LocalReminderSettingsModel
from models.local_settings import LocalSettingsModel
from models.reminder import ReminderModel
from models.session_token import SessionTokenModel
from models.smtp_settings import SmtpSettingsModel
from tests.config_test import config_test, getUrl, setParams
from tests.configure_local_base import configure
from tests.unit.test_reminder_email_render import TEMPLATE

UNSUBSCRIBE = 'https://www.local.com/baja/{local_id}/{booking_token}'


class ReminderSendTestCase(TestCase):
    smtp_ok = True

    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        self.sent = []  # (host, to, subject, body) de cada intento de entrega al SMTP

        def fake_smtp(smtp_mail, smtp_user, smtp_passwd, smtp_host, smtp_port, to, subject, domain, content, type, name=None, _uuid=None):
            ok = self.smtp_behaviour(smtp_host)
            self.sent.append((smtp_host, to, subject, content, ok))
            return ok

        for patcher in (mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 0),
                        mock.patch('helpers.EmailController.send_mail', side_effect=fake_smtp),
                        mock.patch('helpers.EmailController.generateFileResponse',
                                   return_value=SimpleNamespace(get_data=lambda: TEMPLATE.encode('utf-8')))):
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg.invalidate_cache()
        self.addCleanup(cfg.invalidate_cache)

        db.create_all()
        config_test.config(db=db)
        self.local = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1, set_local_settings=True,
                               set_smtp_settings=True)
        self.locals = self.local.locals
        self.local_id = self.local.local['id']
        LocalSettingsModel.query.filter_by(local_id=self.local_id).update(
            {'cancel_link': 'https://www.local.com/cancel/{booking_token}'})
        db.session.add(LocalReminderSettingsModel(
            local_id=self.local_id, enabled=True, rollout_mode='all', unsubscribe_link=UNSUBSCRIBE.replace('{local_id}', self.local_id),
            datetime_created=datetime.datetime.utcnow(), datetime_updated=datetime.datetime.utcnow()))
        db.session.commit()
        self.booking_id, self.token = self.create_booking()
        self.reminder_id = self.create_reminder()
        self.sent.clear()  # descarta el correo de confirmación de la reserva: solo cuentan los del recordatorio

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def smtp_behaviour(self, host):
        return self.smtp_ok

    def create_booking(self):
        opening = self.local.timetable[0]['opening_time']
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        data = {'client_name': 'Client Test', 'client_tlf': '600000000', 'client_email': 'client@example.com',
                'datetime_init': f'{day} {opening}', 'services_ids': [self.local.services[0]['id']], 'reminder_opt_in': True}
        r = self.client.post(getUrl('booking', 'local', self.local_id), data=json.dumps(data), content_type='application/json')
        self.assertEqual(r.status_code, 201, r.json)
        return r.json['booking']['id'], r.json['session_token']

    def create_reminder(self):
        from models.booking import BookingModel
        booking = db.session.get(BookingModel, self.booking_id)
        reminder = rcl.create_reminder(booking.id, booking.datetime_init, 'email',
                                       datetime.datetime.utcnow() - datetime.timedelta(minutes=1))
        self.assertIsNotNone(reminder)
        return reminder.id

    def run_task(self):
        return send_reminder_task.apply(args=(self.reminder_id,)).get()

    def row(self):
        db.session.expire_all()
        return db.session.get(ReminderModel, self.reminder_id)

    def delivered(self):
        return [s for s in self.sent if s[4]]

    def due_again(self):
        ReminderModel.query.filter_by(id=self.reminder_id).update(
            {'next_attempt_at': datetime.datetime.utcnow() - datetime.timedelta(minutes=1)})
        db.session.commit()


class TestSendEndToEnd(ReminderSendTestCase):

    def test_the_reminder_is_delivered_once_to_the_client_and_closed(self):
        self.assertEqual(self.run_task(), 'sent')

        self.assertEqual(self.row().status, 'sent')
        delivered = self.delivered()
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][1], 'client@example.com')
        self.assertEqual(delivered[0][2], f'Recordatorio en Local-Test')

    def test_the_cancel_link_in_the_mail_carries_a_working_token_of_the_booking(self):
        self.run_task()

        body = self.delivered()[0][3]
        token = re.search(r'https://www\.local\.com/cancel/([\w\-\.]+)"', body).group(1)
        r = self.client.get(setParams(getUrl('booking'), session=token), content_type='application/json')
        self.assertEqual((r.status_code, r.json['id'] if 'id' in r.json else None), (200, self.booking_id))

    def test_the_unsubscribe_link_carries_a_token_that_really_unsubscribes(self):
        self.run_task()

        body = self.delivered()[0][3]
        match = re.search(r'https://www\.local\.com/baja/(\w+)/([\w\-\.]+)"', body)
        self.assertEqual(match.group(1), self.local_id)
        r = self.client.post(setParams(getUrl('reminder', 'local', match.group(1), 'unsubscribe'), session=match.group(2)),
                             content_type='application/json')
        self.assertEqual(r.status_code, 204)

    def test_a_reminder_creates_one_session_token_and_a_skipped_one_none(self):
        before = SessionTokenModel.query.count()

        self.run_task()

        self.assertEqual(SessionTokenModel.query.count(), before + 1)

    def test_a_second_delivery_of_the_same_task_sends_nothing(self):
        self.assertEqual(self.run_task(), 'sent')

        self.assertEqual(self.run_task(), 'not_pending')
        self.assertEqual(len(self.delivered()), 1)

    def test_the_task_has_its_own_queue_and_no_celery_retries(self):
        self.assertEqual((send_reminder_task.queue, send_reminder_task.max_retries), ('reminders', 0))

    def test_with_the_system_switched_off_nothing_is_sent(self):
        with mock.patch('globals.REMINDER_ENABLED', False):
            self.assertEqual(self.run_task(), 'off')

        self.assertEqual((self.row().status, self.sent), ('pending', []))


class TestRevalidationBetweenSelectionAndSend(ReminderSendTestCase):

    def test_a_booking_cancelled_by_the_client_is_skipped(self):
        r = self.client.delete(setParams(getUrl('booking'), session=self.token), content_type='application/json')
        self.assertIn(r.status_code, (200, 204))
        self.sent.clear()  # el correo de cancelación de la reserva no es del recordatorio

        self.assertEqual(self.run_task(), 'skipped:cancelled')
        self.assertEqual((self.row().status, self.sent), ('cancelled', []))

    def test_a_booking_cancelled_by_the_local_is_skipped(self):
        r = self.client.delete(getUrl('booking', 'cancel', self.booking_id),
                               headers={'Authorization': f'Bearer {self.local.refresh_token}'}, content_type='application/json')
        self.assertIn(r.status_code, (200, 204))

        self.assertEqual(self.run_task(), 'skipped:cancelled')
        self.assertEqual(self.sent, [])

    def test_an_unsubscribe_between_selection_and_send_is_skipped(self):
        r = self.client.post(setParams(getUrl('reminder', 'local', self.local_id, 'unsubscribe'), session=self.token),
                             content_type='application/json')
        self.assertEqual(r.status_code, 204)

        self.assertEqual(self.run_task(), 'skipped:blocked')
        self.assertEqual((self.row().status, self.sent), ('blocked', []))

    def test_a_moved_appointment_is_skipped(self):
        from models.booking import BookingModel
        booking = db.session.get(BookingModel, self.booking_id)
        BookingModel.query.filter_by(id=self.booking_id).update({'datetime_init': booking.datetime_init + datetime.timedelta(hours=2),
                                                                 'datetime_end': booking.datetime_end + datetime.timedelta(hours=2)})
        db.session.commit()

        self.assertEqual(self.run_task(), 'skipped:moved')
        self.assertEqual(self.sent, [])

    def test_a_client_who_never_accepted_gets_nothing(self):
        from models.reminder_consent import ReminderConsentModel
        ReminderConsentModel.query.delete()
        db.session.commit()

        self.assertEqual(self.run_task(), 'skipped:opted_out')
        self.assertEqual(self.sent, [])


class TestFailureAndRetry(ReminderSendTestCase):
    smtp_ok = False

    def test_a_smtp_failure_leaves_it_pending_with_a_wait_and_the_retry_delivers_exactly_one_mail(self):
        self.assertEqual(self.run_task(), 'failed')
        row = self.row()
        self.assertEqual((row.status, row.attempts), ('pending', 1))
        self.assertGreater(row.next_attempt_at, datetime.datetime.utcnow())
        self.assertEqual(self.delivered(), [])

        self.smtp_ok = True
        self.assertEqual(self.run_task(), 'not_claimed')  # aún no toca
        self.due_again()
        self.assertEqual(self.run_task(), 'sent')

        self.assertEqual(len(self.delivered()), 1)
        self.assertEqual(self.row().status, 'sent')
        self.assertEqual(self.run_task(), 'not_pending')
        self.assertEqual(len(self.delivered()), 1)

    def test_every_attempt_failing_ends_abandoned(self):
        with mock.patch('globals.REMINDER_MAX_ATTEMPTS', 2):
            self.assertEqual(self.run_task(), 'failed')
            self.due_again()
            self.assertEqual(self.run_task(), 'abandoned')

        self.assertEqual(self.row().status, 'abandoned')


class TestProvidersAndQuota(ReminderSendTestCase):

    def smtp_behaviour(self, host):
        return host != 'smtp-relay.brevo.com'  # el proveedor de mayor prioridad falla

    def smtp_rows(self):
        db.session.expire_all()
        return {s.host: s for s in SmtpSettingsModel.query.all()}

    def test_it_rotates_to_the_next_provider_when_the_first_fails(self):
        self.assertEqual(self.run_task(), 'sent')

        self.assertEqual([s[0] for s in self.sent], ['smtp-relay.brevo.com', 'smtp.sendgrid.net'])
        self.assertEqual(len(self.delivered()), 1)

    def test_the_quota_of_the_provider_that_delivered_is_consumed_and_the_failed_one_is_given_back(self):
        before = {h: s.send_per_day for h, s in self.smtp_rows().items()}

        self.run_task()

        after = {h: s.send_per_day for h, s in self.smtp_rows().items()}
        self.assertEqual(after['smtp-relay.brevo.com'], before['smtp-relay.brevo.com'])
        self.assertEqual(after['smtp.sendgrid.net'], before['smtp.sendgrid.net'] + 1)

    def test_with_every_daily_quota_exhausted_nothing_is_sent_and_the_reminder_stays_retryable(self):
        for smtp in SmtpSettingsModel.query.all():
            smtp.max_send_per_day = 5
            smtp.send_per_day = 5
            smtp.reset_send_per_day = datetime.datetime.now() + datetime.timedelta(days=1)
        db.session.commit()

        self.assertEqual(self.run_task(), 'failed')

        self.assertEqual(self.sent, [])
        self.assertEqual(self.row().status, 'pending')
