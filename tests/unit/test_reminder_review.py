"""Revisión agregada de los recordatorios (F1.10): los contadores sobre datos sintéticos, la ventana de histórico, varios locales, que no
escribe nada y la línea de comandos. BD de test (SQLite en memoria)."""
import datetime
import importlib.util
import json
from pathlib import Path

from sqlalchemy import event

from db import db
from helpers import ReminderReview as rv
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.reminder import ReminderModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
NOW = datetime.datetime(2030, 6, 15, 10, 0)  # UTC
MIN = datetime.timedelta(minutes=1)
DAY = datetime.timedelta(days=1)


class ReviewTestCase(DbTestCase):

    def seed(self):
        super().seed()
        self.workers = {}
        for local_id in (A, B):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=local_id[0] + '@example.com',
                                      location='Europe/Madrid', password='x'))
            group, worker = WorkGroupModel(name='G', local_id=local_id), WorkerModel(name='W')
            db.session.add_all([group, worker])
            db.session.flush()
            db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
            self.workers[local_id] = worker.id
        db.session.add(LocalReminderSettingsModel(local_id=A, enabled=True, rollout_mode='percent', rollout_percent=25,
                                                  datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()
        self.count = 0

    def add_reminder(self, status='pending', attempts=0, due=NOW + DAY, created=NOW - DAY, local_id=A):
        self.count += 1
        start = datetime.datetime(2030, 7, 1) + self.count * DAY
        booking = BookingModel(datetime_init=start, datetime_end=start + datetime.timedelta(hours=1), status_id=2,
                               worker_id=self.workers[local_id], datetime_created=created, datetime_updated=created)
        db.session.add(booking)
        db.session.commit()
        db.session.add(ReminderModel(booking_id=booking.id, appointment_start=start, channel='email', status=status, attempts=attempts,
                                     next_attempt_at=due, datetime_created=created, datetime_updated=created))
        db.session.commit()

    def counters(self, local_id=A, **kwargs):
        found = rv.review(local_id, now=NOW, **kwargs)[local_id]
        return dict(found.reminders), found


class TestCounters(ReviewTestCase):

    def test_every_status_is_counted_apart(self):
        self.add_reminder('sent', attempts=1)
        self.add_reminder('sent', attempts=2)
        self.add_reminder('pending')  # espera su hora
        self.add_reminder('pending', due=NOW - MIN)  # ya toca
        self.add_reminder('pending', attempts=1, due=NOW + 15 * MIN)  # fallido, reintento futuro
        self.add_reminder('pending', attempts=2, due=NOW - MIN)  # fallido, reintento que ya toca
        self.add_reminder('sending', attempts=1, due=NOW + 5 * MIN)  # claim vigente
        self.add_reminder('sending', attempts=1, due=NOW - MIN)  # claim caducado
        self.add_reminder('abandoned', attempts=5)
        for terminal in ('cancelled', 'moved', 'opted_out', 'blocked', 'no_contact', 'too_late'):
            self.add_reminder(terminal, attempts=1)

        counters, found = self.counters()

        self.assertEqual(counters, {'sent': 2, 'pending': 2, 'retrying': 2, 'sending': 2, 'sending_expired': 1, 'abandoned': 1,
                                    'cancelled': 1, 'moved': 1, 'opted_out': 1, 'blocked': 1, 'no_contact': 1, 'too_late': 1})
        self.assertEqual(found.due_now, 2)  # el pending que toca y el reintento que toca (no cuenta el sending)

    def test_finished_reminders_only_count_inside_the_window_but_live_ones_always_do(self):
        self.add_reminder('sent', created=NOW - 3 * DAY)
        self.add_reminder('sent', created=NOW - 40 * DAY)
        self.add_reminder('pending', created=NOW - 90 * DAY)
        self.add_reminder('sending', created=NOW - 90 * DAY, due=NOW - MIN)

        counters, _ = self.counters(days=30)

        self.assertEqual((counters['sent'], counters['pending'], counters['sending_expired']), (1, 1, 1))
        self.assertEqual(self.counters(days=7)[0]['sent'], 1)
        self.assertEqual(self.counters(days=60)[0]['sent'], 2)

    def test_the_settings_enrollments_and_blocks_are_reported(self):
        client = ClientModel(local_id=A, phone_norm='34600000001', datetime_created=NOW)
        other = ClientModel(local_id=A, phone_norm='34600000002', datetime_created=NOW)
        db.session.add_all([client, other])
        db.session.commit()
        db.session.add_all([ReminderEnrollmentModel(client_id=client.id, channel='email', source='allowlist', datetime_created=NOW),
                            ReminderEnrollmentModel(client_id=other.id, channel='email', source='percent-25', datetime_created=NOW),
                            BlockedEmailModel(local_id=A, email_norm='a@example.com', source='unsubscribe', datetime_created=NOW),
                            BlockedEmailModel(local_id=A, email_norm='b@example.com', source='staff', datetime_created=NOW),
                            BlockedPhoneModel(local_id=A, phone_norm='34600000003', source='stop', datetime_created=NOW)])
        db.session.commit()

        _, found = self.counters()

        self.assertEqual((found.enabled, found.rollout_mode, found.rollout_percent), (True, 'percent', 25))
        self.assertEqual(dict(found.enrollments), {('email', 'allowlist'): 1, ('email', 'percent-25'): 1})
        self.assertEqual((found.blocked_emails, found.blocked_phones), (2, 1))

    def test_a_local_without_settings_is_reported_as_off(self):
        self.add_reminder('sent', local_id=B)

        _, found = self.counters(B)

        self.assertEqual((found.enabled, found.rollout_mode), (None, None))
        self.assertEqual(found.reminders['sent'], 1)

    def test_locals_are_not_mixed(self):
        self.add_reminder('sent', local_id=A)
        self.add_reminder('abandoned', local_id=B)
        self.add_reminder('abandoned', local_id=B)

        everything = rv.review(now=NOW)

        self.assertEqual(dict(everything[A].reminders), {'sent': 1})
        self.assertEqual(dict(everything[B].reminders), {'abandoned': 2})
        self.assertEqual(dict(rv.review(B, now=NOW)[B].reminders), {'abandoned': 2})
        self.assertNotIn(A, rv.review(B, now=NOW))

    def test_without_any_data_nothing_is_reported(self):
        db.session.query(LocalReminderSettingsModel).delete()
        db.session.commit()

        self.assertEqual(rv.review(now=NOW), {})

    def test_it_only_reads(self):
        self.add_reminder('sent')
        self.add_reminder('pending', due=NOW - MIN)
        statements = []
        listener = lambda *args: statements.append(args[2].lstrip().split()[0].upper())
        event.listen(db.engine, 'before_cursor_execute', listener)
        try:
            rv.review(now=NOW)
        finally:
            event.remove(db.engine, 'before_cursor_execute', listener)

        self.assertTrue(statements)
        self.assertEqual(set(statements), {'SELECT'})


class TestCommandLine(ReviewTestCase):

    @staticmethod
    def script():
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'reminder_review.py'
        spec = importlib.util.spec_from_file_location('reminder_review_script', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_text_report_has_the_settings_and_every_counter(self):
        self.add_reminder('sent')
        self.add_reminder('sending', due=datetime.datetime.utcnow() - MIN)
        script = self.script()

        text = script.run(script.parse_args(['--local', A]))

        self.assertIn('ACTIVADO · modo percent 25%', text)
        for key in script.ORDER + ('due_now',):
            self.assertIn(key, text)
        self.assertIn('sent             1', text)

    def test_json_output_is_valid_and_complete(self):
        self.add_reminder('abandoned', attempts=5)
        script = self.script()

        data = json.loads(script.run(script.parse_args(['--json'])))

        (entry,) = [d for d in data if d['local_id'] == A]
        self.assertEqual(entry['reminders']['abandoned'], 1)
        self.assertEqual(set(entry['reminders']), set(script.ORDER))
        self.assertEqual((entry['enabled'], entry['rollout_percent']), (True, 25))

    def test_no_data_says_so(self):
        db.session.query(LocalReminderSettingsModel).delete()
        db.session.commit()
        script = self.script()

        self.assertEqual(script.run(script.parse_args([])), 'Sin datos de recordatorios.')

    def test_defaults(self):
        args = self.script().parse_args([])

        self.assertEqual((args.local, args.days, args.json), (None, 30, False))
