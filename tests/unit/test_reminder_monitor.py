"""Avisos de salud de los recordatorios (F1.13): cada aviso salta con datos sintéticos justo por encima de su umbral y no por debajo, respeta
la franja de silencio y los locales apagados, y un fallo del aviso no rompe el barrido. BD de test (SQLite); el log se captura."""
import datetime
from unittest import mock

import pytz

from db import db
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from helpers import ReminderController as rc
from helpers import ReminderMonitor as monitor
from helpers import ReminderSweep as sw
from models.local_reminder_settings import LocalReminderQuietHoursModel, LocalReminderSettingsModel
from models.reminder import ReminderModel
from tests.unit.test_reminder_sweep import A, B, CREATED, MIN, NOW, START, SweepTestCase

HOUR = datetime.timedelta(hours=1)


class MonitorTestCase(SweepTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch('globals.log')
        self.log = patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (('REMINDER_ALERT_RETRYING', 2), ('REMINDER_ALERT_OVERDUE_MINUTES', 30)):
            patcher = mock.patch('globals.' + name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rows = 0
        self.db_clear_first()  # la reserva de partida del fixture generaría su propia fila atrasada: solo cuentan las de cada test

    def reminder(self, status='pending', attempts=0, due=NOW + HOUR, updated=NOW, local_id=A):
        """Una fila `reminder` nueva (su propia reserva) con el estado, intentos y vencimiento dados."""
        self.rows += 1
        booking = self.add_booking(local_id=local_id, tlf='6001%05d' % self.rows, email='m%d@example.com' % self.rows,
                                   start=START + datetime.timedelta(days=self.rows))
        db.session.add(ReminderModel(booking_id=booking.id, appointment_start=booking.datetime_init, channel='email', status=status,
                                     attempts=attempts, next_attempt_at=due, datetime_created=updated, datetime_updated=updated))
        db.session.commit()

    def check(self, now=NOW, **kwargs):
        cfg.invalidate_cache()
        return monitor.check(now, cfg.active_locals(), **kwargs)

    def logged(self):
        """`[(nivel, mensaje)]` de los avisos de recordatorios registrados."""
        return [(c.kwargs.get('level'), c.args[0]) for c in self.log.call_args_list if c.args[0].startswith('Reminder alert')]

    def set_quiet(self, start, end):
        db.session.add(LocalReminderQuietHoursModel(local_id=A, quiet_start=start, quiet_end=end, datetime_created=CREATED,
                                                    datetime_updated=CREATED))
        db.session.commit()
        cfg.invalidate_cache()


class TestNothingWrong(MonitorTestCase):

    def test_a_healthy_system_raises_no_alert(self):
        self.reminder('sent', attempts=1)
        self.reminder('pending')  # a su hora, por venir

        report = self.check()

        self.assertEqual((report.alerts, self.logged()), ([], []))
        self.assertEqual((report.retrying, report.overdue, report.sending_expired, report.abandoned_recent), (0, 0, 0, 0))

    def test_without_active_locals_there_is_nothing_to_check(self):
        self.reminder('abandoned', attempts=5)

        report = monitor.check(NOW, {})

        self.assertEqual((report.alerts, self.logged()), ([], []))


class TestRetrying(MonitorTestCase):

    def test_more_failing_reminders_than_the_threshold_is_an_error(self):
        for _ in range(3):
            self.reminder('pending', attempts=1, due=NOW + 15 * MIN)

        report = self.check()

        self.assertEqual((report.retrying, report.alerts), (3, ['retrying']))
        (level, message), = self.logged()
        self.assertEqual(level, 'ERROR')
        self.assertIn('Reminder alert [retrying]: 3 reminders have failed attempts (threshold 2)', message)

    def test_at_the_threshold_it_does_not_fire(self):
        for _ in range(2):
            self.reminder('pending', attempts=2, due=NOW + 15 * MIN)

        report = self.check()

        self.assertEqual((report.retrying, report.alerts), (2, []))

    def test_first_attempts_and_sent_rows_are_not_failures(self):
        for _ in range(4):
            self.reminder('pending', attempts=0)
            self.reminder('sent', attempts=2)

        self.assertEqual(self.check().retrying, 0)


class TestAbandoned(MonitorTestCase):

    def test_a_reminder_abandoned_since_the_previous_sweep_is_an_error(self):
        self.reminder('abandoned', attempts=5, updated=NOW - 4 * MIN)

        report = self.check()

        self.assertEqual((report.abandoned_recent, report.alerts), (1, ['abandoned']))
        self.assertEqual(self.logged()[0][0], 'ERROR')

    def test_an_old_abandonment_does_not_alert_again(self):
        self.reminder('abandoned', attempts=5, updated=NOW - 3 * HOUR)

        report = self.check()

        self.assertEqual((report.abandoned_recent, report.alerts), (0, []))

    def test_the_window_is_two_sweep_intervals(self):
        self.reminder('abandoned', attempts=5, updated=NOW - 9 * MIN)
        self.assertEqual(self.check().abandoned_recent, 1)
        with mock.patch('globals.REMINDER_SWEEP_MINUTES', 3):
            self.assertEqual(self.check().abandoned_recent, 0)


class TestExpiredClaims(MonitorTestCase):

    def test_expired_claims_left_after_the_recovery_are_an_error(self):
        self.reminder('sending', attempts=1, due=NOW - MIN)

        report = self.check()

        self.assertEqual((report.sending_expired, report.alerts), (1, ['sending_expired']))

    def test_a_live_claim_is_not_expired(self):
        self.reminder('sending', attempts=1, due=NOW + 5 * MIN)

        self.assertEqual(self.check().sending_expired, 0)

    def test_a_recovery_is_a_warning_not_an_error(self):
        report = self.check(recovered=2)

        self.assertEqual(report.alerts, ['recovered'])
        (level, message), = self.logged()
        self.assertEqual(level, 'WARNING')
        self.assertIn('2 expired claims were recovered', message)

    def test_a_sweep_recovers_the_claim_and_warns_but_does_not_report_it_as_stuck(self):
        self.reminder('sending', attempts=1, due=NOW - MIN)

        stats = sw.sweep(lambda _id: None, now=NOW)

        self.assertEqual((stats.recovered, stats.sending_expired, stats.alerts), (1, 0, ['recovered']))

    def test_a_sweep_whose_recovery_fails_reports_the_stuck_claim(self):
        self.reminder('sending', attempts=1, due=NOW - MIN)

        with mock.patch.object(rcl, 'recover_expired_claims', return_value=0):
            stats = sw.sweep(lambda _id: None, now=NOW)

        self.assertEqual((stats.sending_expired, stats.alerts), (1, ['sending_expired']))


class TestOverdue(MonitorTestCase):

    def test_a_reminder_due_for_longer_than_the_limit_is_an_error(self):
        self.reminder('pending', due=NOW - 31 * MIN)

        report = self.check()

        self.assertEqual((report.overdue, report.alerts), (1, ['overdue']))
        self.assertIn('more than 30 minutes', self.logged()[0][1])

    def test_one_within_the_limit_is_not(self):
        self.reminder('pending', due=NOW - 29 * MIN)

        self.assertEqual(self.check().overdue, 0)

    def test_nothing_is_overdue_during_the_quiet_hours(self):
        self.set_quiet(datetime.time(9, 0), datetime.time(11, 0))  # NOW son las 10:00 locales: en silencio
        self.reminder('pending', due=NOW - 3 * HOUR)

        self.assertEqual(self.check().overdue, 0)

    def test_nor_just_after_the_quiet_hours_end_but_it_is_after_the_grace_period(self):
        self.set_quiet(datetime.time(9, 0), datetime.time(11, 0))
        self.reminder('pending', due=NOW - HOUR)  # venció a las 09:00 locales, durante el silencio

        in_grace = NOW + 80 * MIN  # 11:20 locales: el silencio acabó hace 20 min (< 30)
        after = NOW + 100 * MIN  # 11:40 locales: ya hace 40 min
        self.assertEqual(self.check(in_grace).overdue, 0)
        self.assertEqual(self.check(after).overdue, 1)

    def test_only_active_locals_count(self):
        db.session.add(LocalReminderSettingsModel(local_id=B, enabled=False, datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        self.reminder('pending', due=NOW - 3 * HOUR, local_id=B)
        self.reminder('abandoned', attempts=5, updated=NOW - MIN, local_id=B)

        report = self.check()

        self.assertEqual((report.overdue, report.abandoned_recent, report.alerts), (0, 0, []))

    def test_a_local_switched_off_after_the_rows_were_created_does_not_alert(self):
        self.reminder('pending', due=NOW - 3 * HOUR)
        LocalReminderSettingsModel.query.filter_by(local_id=A).update({'enabled': False})
        db.session.commit()

        self.assertEqual(self.check().alerts, [])


class TestLastQuietEnd(MonitorTestCase):

    def settings(self, start=datetime.time(21, 0), end=datetime.time(8, 0)):
        return rc.ReminderSettings(location='Europe/Madrid', quiet_start=start, quiet_end=end)

    def test_no_quiet_hours(self):
        self.assertIsNone(monitor.last_quiet_end(pytz.utc.localize(NOW), rc.ReminderSettings(location='Europe/Madrid')))

    def test_the_end_of_today_when_it_has_already_passed(self):
        ended = monitor.last_quiet_end(pytz.utc.localize(NOW), self.settings())  # 10:00 locales: terminó a las 08:00 de hoy

        self.assertEqual(ended.astimezone(pytz.utc).replace(tzinfo=None), datetime.datetime(2030, 6, 1, 6, 0))

    def test_the_end_of_yesterdays_window_when_todays_has_not_come(self):
        ended = monitor.last_quiet_end(pytz.utc.localize(datetime.datetime(2030, 6, 1, 5, 0)), self.settings())  # 07:00 locales: en silencio

        self.assertEqual(ended.astimezone(pytz.utc).replace(tzinfo=None), datetime.datetime(2030, 5, 31, 6, 0))


class TestInTheSweep(MonitorTestCase):

    def test_the_sweep_reports_the_counters_and_the_alerts_in_its_summary_and_log(self):
        for _ in range(3):
            self.reminder('pending', attempts=1, due=NOW + 15 * MIN)
        self.reminder('abandoned', attempts=5, updated=NOW - MIN)

        stats = sw.sweep(lambda _id: None, now=NOW)

        self.assertEqual((stats.retrying, stats.abandoned_recent, sorted(stats.alerts)), (3, 1, ['abandoned', 'retrying']))
        self.assertIn("alerts=['retrying', 'abandoned']", stats.summary().replace("'abandoned', 'retrying'", "'retrying', 'abandoned'"))
        self.assertIn('retrying=3', stats.summary())
        self.assertEqual(sorted(code for _level, message in self.logged() for code in ('retrying', 'abandoned') if f'[{code}]' in message),
                         ['abandoned', 'retrying'])

    def test_a_failing_health_check_does_not_break_the_sweep(self):
        self.reminder('pending', due=NOW - MIN)
        queued = []

        with mock.patch.object(monitor, 'check', side_effect=RuntimeError('boom')):
            stats = sw.sweep(queued.append, now=NOW)

        self.assertEqual((stats.errors, stats.alerts, len(queued)), (0, [], 1))  # el envío se encoló igualmente
        self.assertTrue(any(c.kwargs.get('level') == 'WARNING' and 'health check failed' in c.args[0] for c in self.log.call_args_list))

    def test_a_healthy_sweep_has_empty_alerts(self):
        stats = sw.sweep(lambda _id: None, now=NOW)

        self.assertEqual((stats.alerts, stats.retrying, stats.overdue), ([], 0, 0))

    def test_the_health_check_adds_a_fixed_number_of_queries(self):
        sw.sweep(lambda _id: None, now=NOW)  # la primera pasada estampa la marca de activación: no cuenta
        few = sw.sweep(lambda _id: None, now=NOW).queries
        for _ in range(30):
            self.reminder('pending', attempts=1, due=NOW + HOUR)

        self.assertEqual(sw.sweep(lambda _id: None, now=NOW).queries, few)
