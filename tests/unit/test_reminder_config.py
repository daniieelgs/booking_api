"""Configuración de los recordatorios (F1.5): constantes del sistema, interruptor general, ajustes por local con caché TTL,
validación, marca de activación y multi-local. BD de test (SQLite en memoria)."""
import datetime
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import db
from helpers import ReminderConfig as cfg
from models.local import LocalModel
from models.local_reminder_settings import (LocalReminderActivationModel, LocalReminderQuietHoursModel,
                                            LocalReminderSettingsModel)
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
ROOT = Path(__file__).resolve().parents[2]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ConfigTestCase(DbTestCase):
    system_enabled = True
    ttl = 60

    def setUp(self):
        self.clock = Clock()
        for patcher in (mock.patch('globals.REMINDER_ENABLED', self.system_enabled),
                        mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', self.ttl),
                        mock.patch.object(cfg, '_clock', self.clock)):
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg.invalidate_cache()
        self.addCleanup(cfg.invalidate_cache)
        super().setUp()
        self.statements = []
        event.listen(db.engine, 'before_cursor_execute', self.count_statement)
        self.addCleanup(event.remove, db.engine, 'before_cursor_execute', self.count_statement)

    def count_statement(self, conn, cursor, statement, *args):
        self.statements.append(statement)

    def seed(self):
        super().seed()
        self.workers = {}
        for local_id, email, location in ((A, 'a@example.com', 'Europe/Madrid'), (B, 'b@example.com', 'America/Bogota')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location=location,
                                      password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            db.session.add(group)
            db.session.flush()
            self.workers[local_id] = []
            for _ in range(2):
                worker = WorkerModel(name='W')
                db.session.add(worker)
                db.session.flush()
                db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
                self.workers[local_id].append(worker.id)
        db.session.commit()

    def settings(self, local_id=A, **fields):
        now = datetime.datetime(2030, 1, 1)
        db.session.add(LocalReminderSettingsModel(local_id=local_id, datetime_created=now, datetime_updated=now, **fields))
        db.session.commit()

    def update(self, local_id=A, **fields):
        LocalReminderSettingsModel.query.filter_by(local_id=local_id).update(fields)
        db.session.commit()

    def activation(self, local_id=A):
        db.session.expire_all()
        return LocalReminderActivationModel.query.filter_by(local_id=local_id).first()

    def expire(self):
        self.clock.advance(self.ttl + 1)

    def queries(self):
        return len(self.statements)


class TestSystemConstants(ConfigTestCase):

    def test_defaults(self):
        self.assertEqual(
            (app_globals.DEFAULT_REMINDER_ENABLED, app_globals.DEFAULT_REMINDER_SWEEP_MINUTES,
             app_globals.DEFAULT_REMINDER_SETTINGS_CACHE_SECONDS, app_globals.DEFAULT_REMINDER_EMAIL_DAILY_BUDGET_PCT,
             app_globals.DEFAULT_REMINDER_QUEUE, app_globals.DEFAULT_EMAIL_REMINDER_PAGE),
            (False, 5, 60, 50, 'reminders', 'email_reminder.html'))

    def test_every_constant_is_documented_in_env_example(self):
        example = (ROOT / '.env.example').read_text(encoding='utf-8')
        names = [n for n in dir(app_globals) if (n.startswith('REMINDER_') or n == 'EMAIL_REMINDER_PAGE')
                 and not n.startswith('DEFAULT_')]

        self.assertGreaterEqual(len(names), 13)
        for name in names:
            self.assertIn(name + '=', example, name)

    def test_env_example_values_equal_the_defaults(self):
        example = {line.split('=', 1)[0]: line.split('=', 1)[1] for line in
                   (ROOT / '.env.example').read_text(encoding='utf-8').splitlines()
                   if line.startswith(('REMINDER_', 'EMAIL_REMINDER_PAGE'))}

        for name, value in example.items():
            default = getattr(app_globals, 'DEFAULT_' + name)
            self.assertEqual(value.strip(), str(default), name)

    def test_the_environment_overrides_the_defaults_at_import(self):
        env = dict(os.environ, REMINDER_ENABLED='true', REMINDER_SWEEP_MINUTES='7', REMINDER_QUEUE='other',
                   REMINDER_EMAIL_DAILY_BUDGET_PCT='30', FLASK_DEBUG='1')
        out = subprocess.run([sys.executable, '-I', '-c',
                              'import sys; sys.path.insert(0, %r); import globals as g; '
                              'print(g.REMINDER_ENABLED, g.REMINDER_SWEEP_MINUTES, g.REMINDER_QUEUE, '
                              'g.REMINDER_EMAIL_DAILY_BUDGET_PCT)' % str(ROOT)],
                             env=env, capture_output=True, text=True, cwd=str(ROOT))

        self.assertEqual(out.stdout.strip().splitlines()[-1], 'True 7 other 30', out.stderr[-300:])

    def test_the_switch_is_off_unless_explicitly_on(self):
        for value, expected in (('1', True), ('true', True), ('TRUE', True), ('yes', True), ('0', False),
                                ('false', False), ('', False), ('nonsense', False)):
            env = dict(os.environ, REMINDER_ENABLED=value, FLASK_DEBUG='1')
            out = subprocess.run([sys.executable, '-I', '-c', 'import sys; sys.path.insert(0, %r); import globals as g; '
                                  'print(g.REMINDER_ENABLED)' % str(ROOT)], env=env, capture_output=True, text=True,
                                 cwd=str(ROOT))
            self.assertEqual(out.stdout.strip().splitlines()[-1], str(expected), value)

    def test_the_switch_and_the_ttl_are_read_at_call_time(self):
        self.assertTrue(cfg.system_enabled())
        with mock.patch('globals.REMINDER_ENABLED', False):
            self.assertFalse(cfg.system_enabled())
        with mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 5):
            self.assertEqual(cfg.cache_ttl_seconds(), 5)


class TestSystemSwitchOff(ConfigTestCase):
    system_enabled = False

    def test_no_local_is_active_even_if_enabled_in_the_database(self):
        self.settings(A, enabled=True)

        self.assertIsNone(cfg.get_local_settings(A))
        self.assertEqual(cfg.active_locals(), {})
        self.assertEqual(cfg.local_worker_ids(A), ())

    def test_nothing_is_read_or_written(self):
        self.settings(A, enabled=True)
        before = self.queries()

        cfg.get_snapshot()
        cfg.active_locals()

        self.assertEqual(self.queries(), before)
        self.assertIsNone(self.activation(A))  # tampoco se estampa la activación

    def test_turning_the_switch_on_later_takes_effect_without_a_restart(self):
        self.settings(A, enabled=True)
        self.assertEqual(cfg.active_locals(), {})

        with mock.patch('globals.REMINDER_ENABLED', True):
            self.assertEqual(set(cfg.active_locals()), {A})


class TestLocalSettings(ConfigTestCase):

    def test_a_local_without_a_row_is_off(self):
        self.assertIsNone(cfg.get_local_settings(A))
        self.assertEqual(cfg.active_locals(), {})

    def test_defaults_of_a_bare_row_are_safe(self):
        self.settings(A)

        s = cfg.get_local_settings(A)

        self.assertFalse(s.enabled)
        self.assertEqual((s.channel, s.rollout_mode, s.rollout_percent, s.hours_before, s.min_minutes),
                         ('email', 'allowlist', 0, 24, 60))
        self.assertEqual((s.quiet_start, s.quiet_end, s.activated_at), (None, None, None))
        self.assertEqual(cfg.active_locals(), {})

    def test_the_settings_of_two_locals_apply_separately(self):
        self.settings(A, enabled=True, hours_before=24, consent_text='Texto A')
        self.settings(B, enabled=False, hours_before=48, min_minutes=30)

        a, b = cfg.get_local_settings(A), cfg.get_local_settings(B)

        self.assertEqual((a.enabled, a.hours_before, a.location, a.consent_text),
                         (True, 24, 'Europe/Madrid', 'Texto A'))
        self.assertEqual((b.enabled, b.hours_before, b.min_minutes, b.location), (False, 48, 30, 'America/Bogota'))
        self.assertEqual(set(cfg.active_locals()), {A})

    def test_quiet_hours_are_loaded_when_present_and_absent_otherwise(self):
        self.settings(A, enabled=True)
        self.settings(B, enabled=True)
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=datetime.time(21, 0),
                                                    quiet_end=datetime.time(8, 0),
                                                    datetime_created=datetime.datetime(2030, 1, 1),
                                                    datetime_updated=datetime.datetime(2030, 1, 1)))
        db.session.commit()

        self.assertEqual((cfg.get_local_settings(A).quiet_start, cfg.get_local_settings(A).quiet_end),
                         (datetime.time(21, 0), datetime.time(8, 0)))
        self.assertEqual((cfg.get_local_settings(B).quiet_start, cfg.get_local_settings(B).quiet_end), (None, None))

    def test_worker_ids_are_listed_per_active_local_only(self):
        self.settings(A, enabled=True)
        self.settings(B, enabled=False)

        self.assertEqual(cfg.local_worker_ids(A), tuple(sorted(self.workers[A])))
        self.assertEqual(cfg.local_worker_ids(B), ())  # apagado: no se listan

    def test_a_worker_in_two_groups_of_the_same_local_is_listed_once(self):
        self.settings(A, enabled=True)
        second = WorkGroupModel(name='G2', local_id=A)
        db.session.add(second)
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=second.id, worker_id=self.workers[A][0]))
        db.session.commit()

        self.assertEqual(cfg.local_worker_ids(A), tuple(sorted(self.workers[A])))

    def test_unknown_local_has_nothing(self):
        self.assertIsNone(cfg.get_local_settings('f' * 32))
        self.assertEqual(cfg.local_worker_ids('f' * 32), ())


class TestCache(ConfigTestCase):

    def test_within_the_ttl_the_database_is_not_read_again(self):
        self.settings(A, enabled=True)
        cfg.get_local_settings(A)
        after_first = self.queries()

        self.clock.advance(self.ttl - 1)  # sigue dentro del TTL
        for _ in range(5):
            cfg.get_local_settings(A)
            cfg.active_locals()
            cfg.local_worker_ids(A)

        self.assertEqual(self.queries(), after_first)

    def test_changes_are_applied_after_the_ttl_not_before(self):
        self.settings(A, enabled=True, hours_before=24)
        self.assertEqual(cfg.get_local_settings(A).hours_before, 24)

        self.update(A, hours_before=48)
        self.clock.advance(self.ttl - 1)
        self.assertEqual(cfg.get_local_settings(A).hours_before, 24)  # aún caché

        self.clock.advance(2)
        self.assertEqual(cfg.get_local_settings(A).hours_before, 48)

    def test_all_the_locals_load_together_in_a_handful_of_queries(self):
        self.settings(A, enabled=True)
        self.settings(B, enabled=True)
        cfg.get_snapshot()  # la primera carga estampa las activaciones (escrituras)
        self.expire()
        self.statements.clear()

        cfg.get_snapshot()

        self.assertLessEqual(self.queries(), 5)  # ajustes, franjas, activaciones y workers: no una consulta por local

    def test_a_zero_ttl_reloads_every_time(self):
        with mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 0):
            self.settings(A, enabled=True, hours_before=24)
            cfg.get_local_settings(A)
            self.update(A, hours_before=36)

            self.assertEqual(cfg.get_local_settings(A).hours_before, 36)

    def test_only_configuration_is_cached(self):
        snapshot = cfg.get_snapshot()

        self.assertEqual({f.name for f in cfg.dataclasses.fields(snapshot)}, {'settings', 'workers', 'loaded_at'})

    def test_a_failed_reload_keeps_serving_the_previous_settings(self):
        self.settings(A, enabled=True, hours_before=24)
        cfg.get_local_settings(A)
        self.expire()

        with mock.patch.object(cfg, '_load', side_effect=RuntimeError('db down')), mock.patch.object(app_globals, 'log') as log:
            self.assertEqual(cfg.get_local_settings(A).hours_before, 24)
            cfg.get_local_settings(A)  # dentro del nuevo TTL: no reintenta

        self.assertEqual(log.call_count, 1)
        self.assertEqual(log.call_args.kwargs['level'], 'ERROR')

    def test_a_failed_first_load_sends_nothing(self):
        self.settings(A, enabled=True)

        with mock.patch.object(cfg, '_load', side_effect=RuntimeError('db down')), mock.patch.object(app_globals, 'log'):
            self.assertEqual(cfg.active_locals(), {})

    def test_invalidate_cache_forces_a_reload(self):
        self.settings(A, enabled=True, hours_before=24)
        cfg.get_local_settings(A)
        self.update(A, hours_before=30)

        cfg.invalidate_cache()

        self.assertEqual(cfg.get_local_settings(A).hours_before, 30)


class TestValidation(ConfigTestCase):

    def corrupt(self, local_id=A, **fields):
        """Valores que los CHECK de la BD no dejarían pasar, pero que una edición a mano podría dejar (p. ej. con los
        CHECK sin aplicar). En SQLite se desactivan un momento para simularlo."""
        db.session.execute(db.text('PRAGMA ignore_check_constraints = ON'))
        for column, value in fields.items():
            db.session.execute(db.text('UPDATE local_reminder_settings SET %s = :v WHERE local_id = :l' % column),
                               {'v': value, 'l': local_id})
        db.session.commit()
        db.session.execute(db.text('PRAGMA ignore_check_constraints = OFF'))

    def test_an_invalid_setting_turns_that_local_off_and_logs_once_per_ttl(self):
        self.settings(A, enabled=True)
        self.settings(B, enabled=True)
        self.corrupt(A, hours_before=0)

        with mock.patch.object(app_globals, 'log') as log:
            for _ in range(4):
                cfg.active_locals()
                cfg.get_local_settings(A)
            first = log.call_count
            self.expire()
            cfg.active_locals()

        self.assertEqual(first, 1)
        self.assertEqual(log.call_count, 2)  # una vez más tras caducar
        self.assertEqual(log.call_args.kwargs['level'], 'ERROR')
        self.assertIn(A, log.call_args.args[0])
        self.assertEqual(set(cfg.active_locals()), {B})  # el otro local sigue
        self.assertIsNone(cfg.get_local_settings(A))

    def test_an_unknown_channel_or_mode_is_invalid(self):
        for column, value in (('channel', 'carrier-pigeon'), ('rollout_mode', 'random'), ('rollout_percent', 500),
                              ('min_minutes', -5), ('consent_text', '   ')):
            cfg.invalidate_cache()
            db.session.query(LocalReminderSettingsModel).delete()
            db.session.commit()
            self.settings(A, enabled=True)
            self.corrupt(A, **{column: value})
            with mock.patch.object(app_globals, 'log'):
                self.assertIsNone(cfg.get_local_settings(A), column)

    def test_an_invalid_setting_does_not_touch_the_activation_mark(self):
        self.settings(A, enabled=True)
        cfg.get_local_settings(A)
        stamp = self.activation(A).datetime_created
        self.corrupt(A, hours_before=-1)
        self.expire()

        with mock.patch.object(app_globals, 'log'):
            self.assertIsNone(cfg.get_local_settings(A))

        self.assertEqual(self.activation(A).datetime_created, stamp)

    def test_a_valid_edit_after_an_invalid_one_recovers_the_local(self):
        self.settings(A, enabled=True)
        self.corrupt(A, hours_before=0)
        with mock.patch.object(app_globals, 'log'):
            self.assertIsNone(cfg.get_local_settings(A))

        self.update(A, hours_before=24)
        self.expire()

        self.assertEqual(cfg.get_local_settings(A).hours_before, 24)


class TestActivationMark(ConfigTestCase):

    def test_the_first_time_a_local_is_seen_enabled_it_is_stamped_in_utc(self):
        self.settings(A, enabled=True)
        before = datetime.datetime.utcnow()

        settings = cfg.get_local_settings(A)

        row = self.activation(A)
        self.assertIsNotNone(row)
        self.assertTrue(before - datetime.timedelta(seconds=2) <= row.datetime_created
                        <= datetime.datetime.utcnow() + datetime.timedelta(seconds=2))
        self.assertEqual(settings.activated_at, row.datetime_created)

    def test_a_disabled_local_is_not_stamped(self):
        self.settings(A, enabled=False)

        cfg.get_local_settings(A)

        self.assertIsNone(self.activation(A))
        self.assertIsNone(cfg.get_local_settings(A).activated_at)

    def test_the_mark_is_kept_across_reloads(self):
        self.settings(A, enabled=True)
        cfg.get_local_settings(A)
        stamp = self.activation(A).datetime_created

        for _ in range(3):
            self.expire()
            self.assertEqual(cfg.get_local_settings(A).activated_at, stamp)

        self.assertEqual(LocalReminderActivationModel.query.count(), 1)

    def test_turning_the_local_off_clears_the_mark(self):
        self.settings(A, enabled=True)
        cfg.get_local_settings(A)

        self.update(A, enabled=False)
        self.expire()

        self.assertIsNone(cfg.get_local_settings(A).activated_at)
        self.assertIsNone(self.activation(A))

    def test_turning_it_back_on_restarts_the_mark(self):
        self.settings(A, enabled=True)
        cfg.get_local_settings(A)
        old = self.activation(A)
        old.datetime_created = datetime.datetime(2020, 1, 1)
        db.session.commit()

        self.update(A, enabled=False)
        self.expire()
        cfg.get_local_settings(A)
        self.update(A, enabled=True)
        self.expire()

        settings = cfg.get_local_settings(A)
        self.assertGreater(settings.activated_at, datetime.datetime(2020, 1, 1))
        self.assertEqual(settings.activated_at, self.activation(A).datetime_created)

    def test_each_local_has_its_own_mark(self):
        self.settings(A, enabled=True)
        self.settings(B, enabled=True)

        cfg.get_snapshot()

        self.assertEqual({a.local_id for a in LocalReminderActivationModel.query}, {A, B})

    def test_a_mark_of_a_local_without_settings_row_is_removed(self):
        db.session.add(LocalReminderActivationModel(local_id=A, datetime_created=datetime.datetime(2020, 1, 1)))
        db.session.commit()

        cfg.get_snapshot()

        self.assertIsNone(self.activation(A))

    def test_a_concurrent_stamp_by_another_process_is_reused(self):
        self.settings(A, enabled=True)
        real = cfg.addAndCommit

        def racing(*models, **kwargs):
            db.session.add(LocalReminderActivationModel(local_id=A, datetime_created=datetime.datetime(2029, 5, 5)))
            db.session.commit()
            return real(*models, **kwargs)

        with mock.patch.object(cfg, 'addAndCommit', racing):
            settings = cfg.get_local_settings(A)

        self.assertEqual(settings.activated_at, datetime.datetime(2029, 5, 5))
        self.assertEqual(LocalReminderActivationModel.query.count(), 1)

    def test_the_stamp_is_what_f11_uses_to_skip_old_reminders(self):
        from helpers import ReminderController as rc
        self.settings(A, enabled=True, rollout_mode='all')
        settings = cfg.get_local_settings(A)

        self.assertIsNotNone(settings.activated_at)
        self.assertIsInstance(settings, rc.ReminderSettings)
