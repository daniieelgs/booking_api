"""Purga de datos caducados (#215) sobre la app real (SQLite): lo caducado se borra, lo vigente se queda, el dry-run no toca nada,
los lotes y el tope de tiempo se respetan y un paso que falla no frena los demás."""
import datetime
import os
import tempfile
from unittest import mock

from flask_testing import TestCase

import globals as g
from app import create_app, db
from helpers import Purge
from helpers.Purge import run_purge
from models.booking import BookingModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_PENDING, REMINDER_SENDING, REMINDER_SENT
from models.session_token import SessionTokenModel
from models.user_session import UserSessionModel
from tests.config_test import config_test
from tests.unit.log_support import capture_logs

NOW = datetime.datetime(2026, 12, 5, 12, 0, 0)
DAY = datetime.timedelta(days=1)


class PurgeTestCase(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        SessionTokenModel.query.delete()
        db.session.commit()
        self.sessions = {s.user: s.id for s in UserSessionModel.query.all()}
        for name, value in (('PURGE_BATCH', 500), ('PURGE_PAUSE_MS', 0), ('PURGE_MAX_SECONDS', 600)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.mkdtemp(prefix='booking-purge-')
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))

    def tearDown(self):
        db.session.remove()
        db.drop_all()

    def token(self, key, expires=None, created=None, role=None, name=None):
        db.session.add(SessionTokenModel(id=key, jti=key + '-jti', user_session_id=self.sessions[role or g.LOCAL_ROLE], name=name,
                                         datetime_expires=expires, datetime_created=created))
        db.session.commit()

    def ids(self):
        return {t.id for t in SessionTokenModel.query.all()}

    def booking(self, created, end, status=g.CONFIRMED_STATUS):
        from models.status import StatusModel
        status_id = StatusModel.query.filter_by(status=status).first().id
        db.session.add(BookingModel(datetime_init=end - datetime.timedelta(minutes=30), datetime_end=end, status_id=status_id, datetime_created=created))
        db.session.commit()


class TestTokens(PurgeTestCase):

    def test_only_tokens_expired_beyond_the_grace_period_are_deleted(self):
        self.token('old', NOW - 30 * DAY)
        self.token('grace', NOW - 2 * DAY)       # caducó hace menos del margen (7 días)
        self.token('future', NOW + 10 * DAY)
        found = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual((found.found, found.deleted), (1, 1))
        self.assertEqual(self.ids(), {'grace', 'future'})

    def test_dry_run_counts_and_deletes_nothing(self):
        self.token('old', NOW - 30 * DAY)
        result = run_purge(dry_run=True, steps=['tokens'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted), (1, 0))
        self.assertEqual(self.ids(), {'old'})

    def test_legacy_rows_without_expiry_follow_the_role_rules(self):
        self.token('legacy-local', None, NOW - 200 * DAY)
        self.token('legacy-local-recent', None, NOW - 10 * DAY)
        self.token('legacy-user', None, NOW - 200 * DAY, role=g.USER_ROLE)
        self.token('legacy-admin', None, NOW - 200 * DAY, role=g.ADMIN_ROLE, name='soporte')
        result = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        # El de usuario también se va: sin reservas vigentes ningún token de usuario anterior puede estar vivo (ver TestLegacyUserTokens).
        self.assertEqual(self.ids(), {'legacy-local-recent', 'legacy-admin'})
        self.assertIn('2 sin caducidad conocida que se conservan', result.note)

    def test_deletes_in_batches_until_done(self):
        for i in range(7):
            self.token(f't{i}', NOW - 30 * DAY)
        self.token('keep', NOW + DAY)
        with mock.patch.object(g, 'PURGE_BATCH', 3):
            result = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted), (7, 7))
        self.assertEqual(self.ids(), {'keep'})

    def test_running_twice_is_harmless(self):
        self.token('old', NOW - 30 * DAY)
        run_purge(dry_run=False, steps=['tokens'], now=NOW)
        again = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual((again.found, again.deleted), (0, 0))

    def test_time_limit_stops_and_the_rest_goes_to_the_next_run(self):
        for i in range(4):
            self.token(f't{i}', NOW - 30 * DAY)
        with mock.patch.object(g, 'PURGE_MAX_SECONDS', -1):
            result = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual(result.deleted, 0)
        self.assertIn('tope de tiempo', result.note)
        self.assertEqual(len(self.ids()), 4)

    def test_new_tokens_store_the_jwt_expiry(self):
        # config_test.config() crea el token de admin con generateTokens/access: toda fila nueva lleva la caducidad
        from helpers.security import generateTokens
        generateTokens('1', None, access_token=True, refresh_token=True)
        rows = SessionTokenModel.query.all()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertGreater(row.datetime_expires, datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))


class TestLegacyUserTokens(PurgeTestCase):
    """Tokens de usuario anteriores a #215 (sin caducidad ni reserva enlazada): se borran solo si es imposible que estén vivos (#261)."""

    def user_token(self, key, created):
        self.token(key, None, created, role=g.USER_ROLE)

    def test_a_token_older_than_the_oldest_live_booking_is_deleted_and_the_rest_kept(self):
        self.booking(created=NOW - 100 * DAY, end=NOW + 30 * DAY)             # la reserva vigente más antigua
        self.booking(created=NOW - 5 * DAY, end=NOW + 3 * DAY)
        self.user_token('before', NOW - 150 * DAY)                              # anterior a todas las vigentes: muerto
        self.user_token('margin', NOW - 104 * DAY)                              # dentro del margen de 7 días: se conserva
        self.user_token('of-live', NOW - 100 * DAY)                             # el de la reserva vigente más antigua
        self.user_token('recent', NOW - 2 * DAY)
        result = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual(self.ids(), {'margin', 'of-live', 'recent'})
        self.assertEqual((result.found, result.deleted), (1, 1))

    def test_a_long_lead_booking_protects_every_token_created_after_it(self):
        # Una cita a 3 años vista (como la #3310 de producción) retiene el corte: nunca se borra un token que pudiera ser suyo.
        self.booking(created=NOW - 700 * DAY, end=NOW + 400 * DAY)
        self.user_token('older', NOW - 800 * DAY)
        self.user_token('could-be-hers', NOW - 600 * DAY)
        run_purge(dry_run=False, steps=['tokens'], now=NOW)
        self.assertEqual(self.ids(), {'could-be-hers'})

    def test_finished_bookings_do_not_hold_the_cutoff(self):
        self.booking(created=NOW - 300 * DAY, end=NOW - 200 * DAY, status=g.DONE_STATUS)
        self.booking(created=NOW - 10 * DAY, end=NOW + 2 * DAY)
        self.user_token('of-finished', NOW - 299 * DAY)
        self.user_token('of-live', NOW - 10 * DAY)
        run_purge(dry_run=False, steps=['tokens'], now=NOW)
        self.assertEqual(self.ids(), {'of-live'})

    def test_without_live_bookings_everything_older_than_the_margin_goes(self):
        self.user_token('old', NOW - 30 * DAY)
        self.user_token('just-created', NOW - 3 * DAY)
        run_purge(dry_run=False, steps=['tokens'], now=NOW)
        self.assertEqual(self.ids(), {'just-created'})

    def test_a_live_booking_without_creation_date_blocks_the_deletion(self):
        db.session.add(BookingModel(datetime_init=NOW + DAY, datetime_end=NOW + DAY, status_id=1, datetime_created=None))
        db.session.commit()
        self.user_token('old', NOW - 500 * DAY)
        result = run_purge(dry_run=False, steps=['tokens'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted, self.ids()), (0, 0, {'old'}))

    def test_only_user_tokens_without_name_are_affected(self):
        self.user_token('user', NOW - 500 * DAY)
        self.token('admin', None, NOW - 500 * DAY, role=g.ADMIN_ROLE, name='soporte')
        self.token('with-expiry', NOW + 5 * DAY, NOW - 500 * DAY, role=g.USER_ROLE)
        run_purge(dry_run=False, steps=['tokens'], now=NOW)
        self.assertEqual(self.ids(), {'admin', 'with-expiry'})

    def test_dry_run_counts_and_explains_the_cutoff(self):
        self.booking(created=NOW - 100 * DAY, end=NOW + 30 * DAY)
        self.user_token('before', NOW - 150 * DAY)
        result = run_purge(dry_run=True, steps=['tokens'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted), (1, 0))
        self.assertIn('tokens de usuario anteriores a 2026-08-', result.note)
        self.assertEqual(self.ids(), {'before'})


class TestReminders(PurgeTestCase):

    def reminder(self, booking_id, status, start):
        db.session.add(ReminderModel(booking_id=booking_id, appointment_start=start, channel='email', status=status,
                                     next_attempt_at=start, datetime_created=start, datetime_updated=start))
        db.session.commit()

    def test_only_old_terminal_reminders_are_deleted(self):
        self.reminder(1, REMINDER_SENT, NOW - 100 * DAY)
        self.reminder(2, 'cancelled', NOW - 100 * DAY)
        self.reminder(3, REMINDER_SENT, NOW - 10 * DAY)           # reciente
        self.reminder(4, REMINDER_PENDING, NOW - 100 * DAY)       # vivo
        self.reminder(5, REMINDER_SENDING, NOW - 100 * DAY)       # vivo
        result = run_purge(dry_run=False, steps=['reminders'], now=NOW)[0]
        self.assertEqual(result.deleted, 2)
        self.assertEqual({r.booking_id for r in ReminderModel.query.all()}, {3, 4, 5})

    def test_dry_run_deletes_nothing(self):
        self.reminder(1, REMINDER_SENT, NOW - 100 * DAY)
        result = run_purge(dry_run=True, steps=['reminders'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted), (1, 0))
        self.assertEqual(ReminderModel.query.count(), 1)


class TestFiles(PurgeTestCase):

    def touch(self, name, content='x'):
        path = os.path.join(self.tmp, name)
        with open(path, 'w') as f:
            f.write(content)
        return path

    def test_old_log_files_go_and_today_other_files_and_recent_ones_stay(self):
        old = self.touch('app-2026-08-01.jsonl')
        old_error = self.touch('error-2026-08-01.jsonl')
        recent = self.touch('app-2026-12-04.jsonl')
        today = self.touch('app-2026-12-05.jsonl')
        other = self.touch('notas-2026-08-01.jsonl')
        with mock.patch.dict(os.environ, {'LOG_DIR': self.tmp}):
            result = run_purge(dry_run=False, steps=['logs'], now=NOW)[0]
        self.assertEqual(result.deleted, 2)
        self.assertFalse(os.path.exists(old) or os.path.exists(old_error))
        self.assertTrue(all(os.path.exists(p) for p in (recent, today, other)))

    def test_log_dry_run_keeps_the_files(self):
        old = self.touch('celery-2026-08-01.jsonl')
        with mock.patch.dict(os.environ, {'LOG_DIR': self.tmp}):
            result = run_purge(dry_run=True, steps=['logs'], now=NOW)[0]
        self.assertEqual((result.found, result.deleted), (1, 0))
        self.assertTrue(os.path.exists(old))

    def test_rotated_reports_and_stale_temporaries_go_the_active_file_stays(self):
        active = self.touch('reports.json')
        old = self.touch('reports.20260801_100000.json')
        recent = self.touch('reports.20261201_100000.json')
        stale_tmp = self.touch('reports.json.tmp')
        os.utime(stale_tmp, (0, 0))
        with mock.patch.dict(os.environ, {'REPORTS_FILE': active}):
            result = run_purge(dry_run=False, steps=['reports'], now=NOW)[0]
        self.assertEqual(result.deleted, 2)
        self.assertFalse(os.path.exists(old) or os.path.exists(stale_tmp))
        self.assertTrue(os.path.exists(active) and os.path.exists(recent))


class FakeRedis:
    def __init__(self, ttls):
        self.ttls = ttls

    def scan_iter(self, count=0):
        return iter(self.ttls)

    def ttl(self, key):
        return self.ttls[key]


class TestRedis(PurgeTestCase):

    def test_reports_unexpected_keys_without_ttl_and_never_deletes(self):
        fake = FakeRedis({'celery': -1, 'unacked': -1, '_kombu.binding.default': -1, 'email_claim:1': 300, 'lock:7': -1, 'lock:8': -1,
                          '16f3d2d3-f32a-4c1e-9b0d-6847385537aa.reply.celery.pidbox': -1})  # respuesta de control de Celery: normal
        result = Purge.purge_redis(NOW, False, redis_connection=fake)
        self.assertEqual((result.found, result.deleted), (2, 0))
        self.assertIn('lock*=2', result.note)
        self.assertNotIn('lock:7', result.note)
        self.assertEqual(len(fake.ttls), 7)


class TestRun(PurgeTestCase):

    def test_a_failing_step_does_not_stop_the_others_and_is_logged(self):
        self.token('old', NOW - 30 * DAY)
        with capture_logs() as logs, mock.patch.object(Purge, 'purge_logs', side_effect=RuntimeError('boom')), \
                mock.patch.dict(Purge._STEP_FUNCTIONS, {'logs': Purge.purge_logs}):
            results = run_purge(dry_run=False, steps=['logs', 'tokens'], now=NOW)
            failed = logs.entries(event='purge.failed')
            summary = logs.entries(event='purge.run')
        self.assertEqual(results[0].note, 'error: RuntimeError')
        self.assertEqual(results[1].deleted, 1)
        self.assertEqual(failed[0]['level'], 'ERROR')
        self.assertIn('RuntimeError', failed[0]['error']['stack'])
        self.assertEqual(summary[0]['data']['deleted'], 1)

    def test_an_unknown_step_is_rejected(self):
        with self.assertRaises(ValueError):
            run_purge(steps=['nope'])

    def test_the_run_logs_counts_but_no_personal_data(self):
        self.token('old', NOW - 30 * DAY)
        with capture_logs() as logs:
            run_purge(dry_run=True, steps=['tokens'], now=NOW)
            written = logs.raw()
        self.assertIn('purge.step', written)
        self.assertNotIn('old-jti', written)


class TestTask(PurgeTestCase):

    def test_disabled_task_does_nothing(self):
        from celery_app.tasks import purge_expired
        with mock.patch('celery_app.tasks.PURGE_ENABLED', False), mock.patch('helpers.Purge.run_purge') as run:
            self.assertFalse(purge_expired())
        run.assert_not_called()

    def test_enabled_task_runs_a_real_purge(self):
        from celery_app.tasks import purge_expired
        with mock.patch('celery_app.tasks.PURGE_ENABLED', True), mock.patch('helpers.Purge.run_purge') as run:
            self.assertTrue(purge_expired())
        self.assertFalse(run.call_args.kwargs['dry_run'])

    def test_the_task_is_scheduled_daily_in_the_main_beat(self):
        schedule = self.app.config['CELERY']['beat_schedule']
        self.assertEqual(schedule['purge-expired-data']['task'], 'celery_app.tasks.purge_expired')
