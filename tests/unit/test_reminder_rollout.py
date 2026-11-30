"""Despliegue gradual de recordatorios (F1.9): puntuación de frecuencia y desempate, inscripción a mano, avance 25 -> 50 -> 100 (solo
añade), retroceso de una etapa, modo `all`, `--dry-run`, varios locales y la línea de comandos. BD de test (SQLite)."""
import datetime
import importlib.util
from pathlib import Path

from db import db
from helpers import ReminderRollout as rr
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.reminder import ReminderModel
from models.reminder_enrollment import ReminderEnrollmentModel
from tests.unit.db_support import DbTestCase

A, B = 'a' * 32, 'b' * 32
NOW = datetime.datetime(2030, 6, 15, 10, 0)  # UTC; 12:00 en Madrid
CONFIRMED, CANCELLED = 2, 4  # ids de estado de DbTestCase
CREATED = datetime.datetime(2029, 1, 1)


def month_ago(months, day=10):
    """Fecha de hace `months` meses (relativa a junio de 2030) a las 10:00."""
    month = 6 - months
    year = 2030 + (month - 1) // 12
    return datetime.datetime(year, (month - 1) % 12 + 1, day, 10, 0)


class RolloutTestCase(DbTestCase):

    def seed(self):
        super().seed()
        for local_id in (A, B):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=local_id[0] + '@example.com',
                                      location='Europe/Madrid', password='x'))
        db.session.add(LocalReminderSettingsModel(local_id=A, enabled=True, datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        self.next_phone = 600000000

    def add_client(self, visits=(), local_id=A, status_id=CONFIRMED, phone=None):
        """Un cliente con una cita en cada fecha de `visits`. Devuelve el cliente."""
        self.next_phone += 1
        client = ClientModel(local_id=local_id, phone_norm=phone or '34%d' % self.next_phone, datetime_created=CREATED)
        db.session.add(client)
        db.session.commit()
        for start in visits:
            db.session.add(BookingModel(datetime_init=start, datetime_end=start + datetime.timedelta(hours=1), status_id=status_id,
                                        client_id=client.id, datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        return client

    def enrolled(self, local_id=A, channel='email'):
        db.session.expire_all()
        return {c.phone_norm: e.source for e, c in (db.session.query(ReminderEnrollmentModel, ClientModel)
                                                    .join(ClientModel, ClientModel.id == ReminderEnrollmentModel.client_id)
                                                    .filter(ClientModel.local_id == local_id,
                                                            ReminderEnrollmentModel.channel == channel))}

    def settings(self, local_id=A):
        db.session.expire_all()
        row = LocalReminderSettingsModel.query.filter_by(local_id=local_id).one()
        return row.rollout_mode, row.rollout_percent

    def ranking(self, local_id=A):
        return [s.client_id for s in rr.frequency_ranking(local_id, NOW)]


class TestFrequencyScore(RolloutTestCase):

    def test_more_distinct_months_beats_more_bookings_in_one_month(self):
        loyal = self.add_client([month_ago(1), month_ago(3), month_ago(5)])
        burst = self.add_client([month_ago(1, 2), month_ago(1, 9), month_ago(1, 16), month_ago(1, 23), month_ago(1, 28)])

        self.assertEqual(self.ranking(), [loyal.id, burst.id])

    def test_same_months_then_more_bookings(self):
        few = self.add_client([month_ago(1), month_ago(2)])
        many = self.add_client([month_ago(1, 3), month_ago(1, 4), month_ago(2, 3)])

        self.assertEqual(self.ranking(), [many.id, few.id])

    def test_same_months_and_bookings_then_the_most_recent_visit(self):
        old = self.add_client([month_ago(2), month_ago(4)])
        recent = self.add_client([month_ago(1), month_ago(4, 11)])

        self.assertEqual(self.ranking(), [recent.id, old.id])

    def test_a_full_tie_is_broken_by_client_id_so_the_order_is_repeatable(self):
        clients = [self.add_client([month_ago(1)]) for _ in range(4)]

        for _ in range(3):
            self.assertEqual(self.ranking(), [c.id for c in clients])

    def test_the_ranking_does_not_depend_on_the_order_the_database_returns_the_rows(self):
        scores = [rr.ClientScore(i, '34%d' % i, 1, 1, month_ago(1)) for i in (5, 2, 9, 1)]

        ordered = sorted(scores, key=rr.rank_key)

        self.assertEqual([s.client_id for s in ordered], [1, 2, 5, 9])
        self.assertEqual(sorted(reversed(scores), key=rr.rank_key), ordered)

    def test_clients_without_visits_come_last_in_id_order(self):
        quiet_a, quiet_b = self.add_client(), self.add_client()
        active = self.add_client([month_ago(1)])

        self.assertEqual(self.ranking(), [active.id, quiet_a.id, quiet_b.id])

    def test_only_the_last_twelve_months_count(self):
        recent = self.add_client([month_ago(2)])
        old = self.add_client([month_ago(13), month_ago(14), month_ago(15)])

        scores = {s.client_id: s for s in rr.frequency_ranking(A, NOW)}
        self.assertEqual((scores[recent.id].months, scores[old.id].months, scores[old.id].bookings), (1, 0, 0))
        self.assertEqual(self.ranking(), [recent.id, old.id])

    def test_future_and_cancelled_bookings_do_not_count(self):
        client = self.add_client([datetime.datetime(2030, 7, 1, 10, 0)])
        cancelled = self.add_client([month_ago(1)], status_id=CANCELLED)

        scores = {s.client_id: s for s in rr.frequency_ranking(A, NOW)}
        self.assertEqual((scores[client.id].bookings, scores[cancelled.id].bookings), (0, 0))

    def test_the_window_uses_the_local_wall_clock(self):
        client = self.add_client([datetime.datetime(2030, 6, 15, 11, 30)])  # 11:30 local < las 12:00 locales de NOW

        self.assertEqual(rr.frequency_ranking(A, NOW)[0].bookings, 1)

    def test_clients_of_other_locals_are_not_ranked(self):
        mine = self.add_client([month_ago(1)])
        self.add_client([month_ago(1), month_ago(2)], local_id=B)

        self.assertEqual(self.ranking(), [mine.id])

    def test_an_unknown_local_is_an_error(self):
        with self.assertRaises(rr.RolloutError):
            rr.frequency_ranking('z' * 32, NOW)


class TestAllowAndRemove(RolloutTestCase):

    def test_allow_enrolls_by_phone_in_any_format_with_the_allowlist_source(self):
        client = self.add_client(phone='34600111222')

        result = rr.allow(A, ['600 111 222'], now=NOW)

        self.assertEqual((result.added, result.already, result.not_found), (1, 0, []))
        self.assertEqual(self.enrolled(), {client.phone_norm: 'allowlist'})
        self.assertEqual(ReminderEnrollmentModel.query.one().datetime_created, NOW)

    def test_allow_is_idempotent_and_never_changes_an_existing_source(self):
        client = self.add_client([month_ago(1)])
        rr.advance(A, 25, now=NOW)

        result = rr.allow(A, [client.phone_norm], now=NOW + datetime.timedelta(days=1))

        self.assertEqual((result.added, result.already), (0, 1))
        self.assertEqual(self.enrolled(), {client.phone_norm: 'percent-25'})

    def test_unknown_or_invalid_phones_are_reported_not_created(self):
        self.add_client(phone='34600111222')

        result = rr.allow(A, ['699999999', 'no-es-un-telefono'], now=NOW)

        self.assertEqual((result.added, result.not_found), (0, ['699999999', 'no-es-un-telefono']))
        self.assertEqual(ClientModel.query.count(), 1)

    def test_a_phone_is_looked_up_only_in_the_given_local(self):
        self.add_client(phone='34600111222', local_id=B)

        result = rr.allow(A, ['600111222'], now=NOW)

        self.assertEqual((result.added, result.not_found), (0, ['600111222']))

    def test_remove_drops_the_enrollment_whatever_its_source(self):
        manual, staged = self.add_client(phone='34600111222'), self.add_client([month_ago(1)], phone='34600111333')
        rr.allow(A, ['600111222'], now=NOW)
        rr.advance(A, 25, now=NOW)

        result = rr.remove(A, ['600111222', '600111333'])

        self.assertEqual(result.removed, 2)
        self.assertEqual(self.enrolled(), {})
        self.assertEqual((manual.id is not None, staged.id is not None), (True, True))

    def test_remove_does_not_touch_the_reminders_already_created(self):
        client = self.add_client([month_ago(1)], phone='34600111222')
        booking = BookingModel.query.filter_by(client_id=client.id).one()
        db.session.add(ReminderModel(booking_id=booking.id, appointment_start=booking.datetime_init, channel='email', status='sent',
                                     attempts=1, next_attempt_at=NOW, datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()
        rr.allow(A, ['600111222'], now=NOW)

        rr.remove(A, ['600111222'])

        self.assertEqual(ReminderModel.query.one().status, 'sent')

    def test_enrollments_are_per_channel(self):
        client = self.add_client(phone='34600111222')
        rr.allow(A, ['600111222'], channel='whatsapp', now=NOW)

        self.assertEqual((self.enrolled(channel='email'), self.enrolled(channel='whatsapp')),
                         ({}, {client.phone_norm: 'allowlist'}))
        with self.assertRaises(rr.RolloutError):
            rr.allow(A, ['600111222'], channel='sms')

    def test_list_shows_phone_source_and_moment_in_enrollment_order(self):
        first, second = self.add_client(phone='34600111222'), self.add_client(phone='34600111333')
        rr.allow(A, ['600111333'], now=NOW)
        rr.allow(A, ['600111222'], now=NOW + datetime.timedelta(hours=1))

        rows = rr.list_enrolled(A)

        self.assertEqual([(p, s) for p, s, _ in rows], [(second.phone_norm, 'allowlist'), (first.phone_norm, 'allowlist')])

    def test_dry_run_writes_nothing(self):
        self.add_client(phone='34600111222')

        result = rr.allow(A, ['600111222'], dry_run=True, now=NOW)

        self.assertEqual((result.added, result.dry_run, self.enrolled()), (1, True, {}))


class TestAdvance(RolloutTestCase):

    def setUp(self):
        super().setUp()
        # 8 clientes; el de teléfono ...001 es el más frecuente, el ...008 el menos
        self.clients = [self.add_client([month_ago(m) for m in range(1, 9 - i)]) for i in range(8)]

    def phones(self, count):
        return {c.phone_norm for c in self.clients[:count]}

    def test_each_stage_enrolls_the_most_frequent_clients_up_to_its_share(self):
        rr.advance(A, 25, now=NOW)
        self.assertEqual(set(self.enrolled()), self.phones(2))
        rr.advance(A, 50, now=NOW)
        self.assertEqual(set(self.enrolled()), self.phones(4))
        rr.advance(A, 100, now=NOW)
        self.assertEqual(set(self.enrolled()), self.phones(8))

    def test_a_stage_only_adds_and_keeps_the_source_of_the_earlier_ones(self):
        rr.advance(A, 25, now=NOW)
        before = dict(self.enrolled())

        rr.advance(A, 50, now=NOW + datetime.timedelta(days=7))

        after = self.enrolled()
        for phone, source in before.items():
            self.assertEqual(after[phone], source)
        self.assertEqual(sorted(set(after.values())), ['percent-25', 'percent-50'])
        self.assertEqual(sum(1 for s in after.values() if s == 'percent-50'), 2)

    def test_the_share_rounds_up_so_a_small_local_never_gets_zero(self):
        for client in self.clients[2:]:
            ClientModel.query.filter_by(id=client.id).delete()  # quedan 2 clientes (con reservas huérfanas, da igual)
        db.session.commit()

        result = rr.advance(A, 25, now=NOW)

        self.assertEqual((result.universe, result.target, result.added), (2, 1, 1))

    def test_repeating_a_stage_is_safe_and_adds_only_new_top_clients(self):
        rr.advance(A, 25, now=NOW)
        again = rr.advance(A, 25, now=NOW)
        self.assertEqual((again.added, again.already), (0, 2))

        newcomer = self.add_client([month_ago(m) for m in range(1, 13)])  # el más frecuente de todos
        third = rr.advance(A, 25, now=NOW)

        self.assertEqual(third.added, 1)
        self.assertEqual(self.enrolled()[newcomer.phone_norm], 'percent-25')

    def test_the_order_is_deterministic(self):
        rr.advance(A, 50, dry_run=True, now=NOW)
        rr.advance(A, 50, now=NOW)
        first = set(self.enrolled())
        db.session.query(ReminderEnrollmentModel).delete()
        db.session.commit()
        rr.advance(A, 50, now=NOW)

        self.assertEqual(set(self.enrolled()), first)
        self.assertEqual(first, self.phones(4))

    def test_manual_enrollments_count_inside_the_top_and_stay_when_outside_it(self):
        rr.allow(A, [self.clients[0].phone_norm, self.clients[7].phone_norm], now=NOW)

        result = rr.advance(A, 25, now=NOW)

        self.assertEqual((result.added, result.already), (1, 1))  # el top-2 ya tenía al 1.º; entra el 2.º
        sources = self.enrolled()
        self.assertEqual(sources[self.clients[0].phone_norm], 'allowlist')
        self.assertEqual(sources[self.clients[7].phone_norm], 'allowlist')  # el último sigue inscrito a mano
        self.assertEqual(sources[self.clients[1].phone_norm], 'percent-25')

    def test_it_sets_the_local_to_percent_mode_and_never_lowers_the_share(self):
        rr.advance(A, 50, now=NOW)
        self.assertEqual(self.settings(), ('percent', 50))

        with self.assertRaises(rr.RolloutError):
            rr.advance(A, 25, now=NOW)
        self.assertEqual(self.settings(), ('percent', 50))

    def test_it_does_not_touch_the_reminders_already_created(self):
        booking = BookingModel.query.filter_by(client_id=self.clients[0].id).first()
        db.session.add(ReminderModel(booking_id=booking.id, appointment_start=booking.datetime_init, channel='email', status='sent',
                                     attempts=1, next_attempt_at=NOW, datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()

        for stage in (25, 50, 100):
            rr.advance(A, stage, now=NOW)

        row = ReminderModel.query.one()
        self.assertEqual((row.status, row.attempts, row.next_attempt_at), ('sent', 1, NOW))

    def test_dry_run_reports_but_writes_nothing_not_even_the_settings(self):
        result = rr.advance(A, 50, dry_run=True, now=NOW)

        self.assertEqual((result.universe, result.target, result.added), (8, 4, 4))
        self.assertEqual((self.enrolled(), self.settings()), ({}, ('allowlist', 0)))

    def test_it_needs_the_settings_row_and_a_valid_stage_and_channel(self):
        self.add_client([month_ago(1)], local_id=B)
        with self.assertRaises(rr.RolloutError):
            rr.advance(B, 25, now=NOW)  # B no tiene ajustes: no se crean aquí
        with self.assertRaises(rr.RolloutError):
            rr.advance(A, 30, now=NOW)
        with self.assertRaises(rr.RolloutError):
            rr.advance(A, 25, channel='sms', now=NOW)

    def test_other_locals_are_not_affected(self):
        other = self.add_client([month_ago(1)], local_id=B)
        db.session.add(LocalReminderSettingsModel(local_id=B, datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()

        rr.advance(A, 100, now=NOW)

        self.assertEqual((self.enrolled(B), self.settings(B)), ({}, ('allowlist', 0)))
        self.assertIsNotNone(other.id)


class TestRollback(RolloutTestCase):

    def setUp(self):
        super().setUp()
        self.clients = [self.add_client([month_ago(m) for m in range(1, 9 - i)]) for i in range(8)]
        rr.allow(A, [self.clients[7].phone_norm], now=NOW)
        for stage in (25, 50, 100):
            rr.advance(A, stage, now=NOW)

    def test_rolling_back_a_stage_removes_only_its_enrollments_and_lowers_the_share(self):
        result = rr.rollback(A, 100, now=NOW)

        self.assertEqual(result.removed, 3)  # el 5.º, 6.º y 7.º; el 8.º estaba inscrito a mano y se queda
        self.assertEqual(self.settings(), ('percent', 50))
        sources = self.enrolled()
        self.assertEqual(sources[self.clients[7].phone_norm], 'allowlist')
        self.assertEqual(sorted(set(sources.values())), ['allowlist', 'percent-25', 'percent-50'])

    def test_rolling_back_the_first_stage_goes_to_zero_and_keeps_manual_enrollments(self):
        rr.rollback(A, 100, now=NOW)
        rr.rollback(A, 50, now=NOW)
        rr.rollback(A, 25, now=NOW)

        self.assertEqual(self.settings(), ('percent', 0))
        self.assertEqual(self.enrolled(), {self.clients[7].phone_norm: 'allowlist'})

    def test_rolling_back_a_stage_that_is_not_the_current_one_keeps_the_share(self):
        rr.rollback(A, 25, now=NOW)

        self.assertEqual(self.settings(), ('percent', 100))
        self.assertNotIn('percent-25', set(self.enrolled().values()))

    def test_rollback_dry_run_writes_nothing(self):
        before, settings = self.enrolled(), self.settings()

        result = rr.rollback(A, 100, dry_run=True, now=NOW)

        self.assertEqual((result.removed, self.enrolled(), self.settings()), (3, before, settings))

    def test_rollback_does_not_touch_the_reminders_already_created(self):
        booking = BookingModel.query.filter_by(client_id=self.clients[6].id).first()
        db.session.add(ReminderModel(booking_id=booking.id, appointment_start=booking.datetime_init, channel='email', status='sent',
                                     attempts=1, next_attempt_at=NOW, datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()

        rr.rollback(A, 100, now=NOW)

        self.assertEqual(ReminderModel.query.one().status, 'sent')

    def test_rollback_only_affects_its_own_local(self):
        other = self.add_client([month_ago(1)], local_id=B)
        db.session.add(LocalReminderSettingsModel(local_id=B, datetime_created=CREATED, datetime_updated=CREATED))
        db.session.commit()
        rr.advance(B, 100, now=NOW)

        rr.rollback(A, 100, now=NOW)

        self.assertEqual(self.enrolled(B), {other.phone_norm: 'percent-100'})


class TestMode(RolloutTestCase):

    def test_all_mode_needs_no_enrollment_and_keeps_the_existing_ones(self):
        client = self.add_client([month_ago(1)])
        rr.allow(A, [client.phone_norm], now=NOW)

        result = rr.set_mode(A, 'all', now=NOW)

        self.assertEqual((result.rollout_mode, self.settings()[0]), ('all', 'all'))
        self.assertEqual(self.enrolled(), {client.phone_norm: 'allowlist'})

    def test_invalid_mode_and_missing_settings_are_errors(self):
        with self.assertRaises(rr.RolloutError):
            rr.set_mode(A, 'everyone')
        with self.assertRaises(rr.RolloutError):
            rr.set_mode(B, 'all')

    def test_mode_dry_run_writes_nothing(self):
        rr.set_mode(A, 'all', dry_run=True)

        self.assertEqual(self.settings(), ('allowlist', 0))


class TestCommandLine(RolloutTestCase):

    @staticmethod
    def script():
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'reminder_rollout.py'
        spec = importlib.util.spec_from_file_location('reminder_rollout_script', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def run_cli(self, *argv):
        script = self.script()
        return script.run(script.parse_args(list(argv)))

    def test_writing_commands_need_yes_or_dry_run(self):
        self.add_client(phone='34600111222')

        with self.assertRaises(rr.RolloutError):
            self.run_cli('allow', '--local', A, '--phone', '600111222')
        self.assertEqual(self.enrolled(), {})

        self.run_cli('allow', '--local', A, '--phone', '600111222', '--yes')
        self.assertEqual(set(self.enrolled()), {'34600111222'})

    def test_dry_run_prints_what_it_would_do_and_writes_nothing(self):
        for i in range(4):
            self.add_client([month_ago(1)])

        text = self.run_cli('advance', '--local', A, '--percent', '50', '--dry-run')

        self.assertIn('MODO PRUEBA', text)
        self.assertIn('clientes del local:        4', text)
        self.assertEqual((self.enrolled(), self.settings()), ({}, ('allowlist', 0)))

    def test_phones_come_from_a_file_ignoring_blank_lines_and_comments(self):
        for phone in ('34600111222', '34600111333'):
            self.add_client(phone=phone)
        path = Path(self.id().replace('.', '_') + '.txt')
        path.write_text('# clientes de prueba\n600111222\n\n  600111333  \n', encoding='utf-8')
        self.addCleanup(path.unlink)

        text = self.run_cli('allow', '--local', A, '--file', str(path), '--yes')

        self.assertEqual(len(self.enrolled()), 2)
        self.assertIn('inscritos ahora:        2', text)

    def test_list_masks_the_phones_unless_asked(self):
        self.add_client(phone='34600111222')
        rr.allow(A, ['600111222'], now=NOW)

        masked = self.run_cli('list', '--local', A)
        full = self.run_cli('list', '--local', A, '--show-phones')

        self.assertNotIn('34600111222', masked)
        self.assertIn('34******222', masked)
        self.assertIn('34600111222', full)

    def test_a_missing_phone_argument_and_an_invalid_stage_are_rejected(self):
        with self.assertRaises(rr.RolloutError):
            self.run_cli('allow', '--local', A, '--yes')
        with self.assertRaises(SystemExit):
            self.script().parse_args(['advance', '--local', A, '--percent', '30'])

    def test_advance_and_rollback_through_the_cli(self):
        for _ in range(4):
            self.add_client([month_ago(1)])

        self.run_cli('advance', '--local', A, '--percent', '50', '--yes')
        self.assertEqual((len(self.enrolled()), self.settings()), (2, ('percent', 50)))
        self.run_cli('rollback', '--local', A, '--stage', '50', '--yes')
        self.assertEqual((len(self.enrolled()), self.settings()), (0, ('percent', 25)))
        self.run_cli('mode', '--local', A, 'all', '--yes')
        self.assertEqual(self.settings()[0], 'all')
