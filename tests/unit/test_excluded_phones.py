"""Teléfonos excluidos de los recordatorios (#177): los que no identifican a un cliente (pruebas, del salón, de relleno).

Un teléfono de la lista equivale a que el número no existiera como cliente: sin WhatsApp, sin inscripción ni ranking en el
despliegue gradual y con el consentimiento mirado solo por reserva. El email sigue igual en modo `all`. No es una baja.
Reglas puras, lista, despliegue gradual, barrido, revalidación al enviar y línea de comandos. BD de test (SQLite)."""
import datetime
import importlib.util
import unittest
from pathlib import Path

from db import db
from helpers import ExcludedPhones as ep
from helpers import ReminderController as rc
from helpers import ReminderRollout as rr
from helpers.ReminderController import BookingInfo, ClientInfo, ReminderSettings
from models.excluded_phone import ExcludedPhoneModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from tests.unit.test_reminder_rollout import A, B, NOW as ROLLOUT_NOW, RolloutTestCase, month_ago
from tests.unit.test_reminder_sweep import CREATED, SweepTestCase

D = datetime.datetime
LOCATION = 'Europe/Madrid'
EXCLUDED = '34600000000'


def settings(**overrides):
    base = dict(location=LOCATION, enabled=True, activated_at=D(2030, 1, 1), rollout_mode=rc.ROLLOUT_ALL)
    base.update(overrides)
    return ReminderSettings(**base)


def booking(**overrides):
    base = dict(status='C', datetime_init=D(2030, 6, 11, 12, 0), datetime_created=D(2030, 6, 1, 9, 0),
                opt_in=True, email='client@example.com', phone=EXCLUDED)
    base.update(overrides)
    return BookingInfo(**base)


class TestRules(unittest.TestCase):
    """Funciones puras de `ReminderController`."""

    NOW = rc.naiveToAware(D(2030, 6, 10, 12, 0), LOCATION)

    def test_an_excluded_phone_never_gets_whatsapp(self):
        whatsapp = settings(channel=rc.CHANNEL_WHATSAPP)
        client = ClientInfo(opt_in=True, opt_in_text='Texto', excluded=True)

        channel = rc.resolve_channel(whatsapp, booking(), client, ('whatsapp', 'email'))

        self.assertEqual(channel, rc.CHANNEL_EMAIL)  # cae al email de esa reserva, nunca a WhatsApp

    def test_a_normal_client_still_gets_whatsapp(self):
        whatsapp = settings(channel=rc.CHANNEL_WHATSAPP)

        channel = rc.resolve_channel(whatsapp, booking(), ClientInfo(opt_in=True, opt_in_text='Texto'), ('whatsapp', 'email'))

        self.assertEqual(channel, rc.CHANNEL_WHATSAPP)

    def test_in_all_mode_an_excluded_phone_gets_its_email_reminder(self):
        client = ClientInfo(opt_in=True, excluded=True)

        self.assertIsNone(rc.eligibility_reason(booking(), client, settings(), self.NOW, True, ()))

    def test_an_excluded_phone_counts_as_not_enrolled_in_list_and_percent_modes(self):
        client = ClientInfo(opt_in=True, excluded=True)
        for mode in (rc.ROLLOUT_ALLOWLIST, rc.ROLLOUT_PERCENT):
            with self.subTest(mode=mode):
                reason = rc.eligibility_reason(booking(), client, settings(rollout_mode=mode), self.NOW, True, ('email',))
                self.assertEqual(reason, rc.NOT_ELIGIBLE_NOT_ENROLLED)

    def test_a_normal_client_enrolled_by_phone_is_eligible_in_percent_mode(self):
        reason = rc.eligibility_reason(booking(), ClientInfo(opt_in=True), settings(rollout_mode=rc.ROLLOUT_PERCENT), self.NOW, True, ('email',))

        self.assertIsNone(reason)

    def test_consent_of_an_excluded_phone_is_decided_per_booking(self):
        # otra persona que reservó con el mismo teléfono rechazó: no debe afectar a esta reserva
        client = ClientInfo(opt_in=False, excluded=True)

        self.assertIsNone(rc.has_consent(booking(opt_in=True), client))
        self.assertEqual(rc.has_consent(booking(opt_in=False), client), rc.NOT_ELIGIBLE_BOOKING_OPT_OUT)

    def test_consent_of_a_normal_client_is_still_the_latest_decision(self):
        self.assertEqual(rc.has_consent(booking(opt_in=True), ClientInfo(opt_in=False)), rc.NOT_ELIGIBLE_CLIENT_OPT_OUT)

    def test_a_booking_that_did_not_accept_gets_nothing_even_in_an_excluded_phone(self):
        reason = rc.eligibility_reason(booking(opt_in=False), ClientInfo(excluded=True), settings(), self.NOW, True, ())

        self.assertEqual(reason, rc.NOT_ELIGIBLE_BOOKING_OPT_OUT)

    def test_the_list_does_not_replace_an_unsubscribe(self):
        client = ClientInfo(opt_in=True, excluded=True, email_blocked=True)

        self.assertEqual(rc.eligibility_reason(booking(), client, settings(), self.NOW, True, ()), rc.NOT_ELIGIBLE_BLOCKED)

    def test_a_phone_unsubscribe_does_not_stop_the_email_and_the_list_does_not_either(self):
        client = ClientInfo(opt_in=True, excluded=True, phone_blocked=True)

        self.assertIsNone(rc.eligibility_reason(booking(), client, settings(), self.NOW, True, ()))

    def test_revalidation_before_sending_skips_a_phone_excluded_after_the_row_was_created(self):
        client = ClientInfo(opt_in=True, excluded=True)
        start = booking().datetime_init

        for mode in (rc.ROLLOUT_ALLOWLIST, rc.ROLLOUT_PERCENT):
            self.assertEqual(rc.should_skip(booking(), client, start, rc.CHANNEL_EMAIL, self.NOW, settings(rollout_mode=mode)),
                             rc.SKIP_BLOCKED)
        self.assertEqual(rc.should_skip(booking(), client, start, rc.CHANNEL_WHATSAPP, self.NOW, settings()), rc.SKIP_BLOCKED)

    def test_revalidation_lets_the_email_of_an_excluded_phone_go_in_all_mode(self):
        client = ClientInfo(opt_in=True, excluded=True)

        self.assertIsNone(rc.should_skip(booking(), client, booking().datetime_init, rc.CHANNEL_EMAIL, self.NOW, settings()))


class ExcludedListTestCase(RolloutTestCase):

    def excluded(self, local_id=A):
        db.session.expire_all()
        return {p: r for p, r in db.session.query(ExcludedPhoneModel.phone_norm, ExcludedPhoneModel.reason)
                .filter(ExcludedPhoneModel.local_id == local_id)}


class TestTheList(ExcludedListTestCase):

    def test_phones_are_stored_normalized_with_a_free_text_reason(self):
        result = ep.add(A, ['611 22 33 44', '666666666', '600000000'], 'salon y pruebas')

        self.assertEqual((result.added, result.already, result.unusable), (3, 0, []))
        self.assertEqual(self.excluded(), {'34611223344': 'salon y pruebas', '34666666666': 'salon y pruebas',
                                           '34600000000': 'salon y pruebas'})

    def test_a_phone_that_is_not_a_usable_mobile_is_kept_by_its_digits(self):
        ep.add(A, ['000000000'], 'relleno')

        self.assertEqual(self.excluded(), {'000000000': 'relleno'})
        self.assertIsNone(rr.normalize_phone('000000000'))  # de por sí no genera cliente ni WhatsApp

    def test_adding_twice_is_idempotent_and_keeps_the_first_reason(self):
        ep.add(A, ['666666666'], 'relleno')

        again = ep.add(A, ['666 666 666', '+34 666666666'], 'otro motivo')

        self.assertEqual((again.added, again.already), (0, 1))
        self.assertEqual(self.excluded(), {'34666666666': 'relleno'})

    def test_text_that_is_not_a_phone_is_reported_not_stored(self):
        result = ep.add(A, ['hola', '600000000'], 'test')

        self.assertEqual((result.added, result.unusable), (1, ['hola']))

    def test_the_reason_is_required_and_has_a_length_limit(self):
        for reason in ('', '   ', None):
            with self.assertRaises(ep.ExcludedPhoneError):
                ep.add(A, ['600000000'], reason)
        with self.assertRaises(ep.ExcludedPhoneError):
            ep.add(A, ['600000000'], 'x' * 101)
        self.assertEqual(self.excluded(), {})

    def test_an_unknown_local_is_an_error(self):
        with self.assertRaises(ep.ExcludedPhoneError):
            ep.add('z' * 32, ['600000000'], 'test')

    def test_the_list_is_per_local(self):
        ep.add(A, ['600000000'], 'test')

        self.assertEqual(ep.excluded_among(A, [EXCLUDED]), {EXCLUDED})
        self.assertEqual(ep.excluded_among(B, [EXCLUDED]), set())
        self.assertFalse(ep.is_excluded(B, EXCLUDED))

    def test_dry_run_writes_nothing(self):
        result = ep.add(A, ['600000000'], 'test', dry_run=True)

        self.assertEqual(result.added, 1)
        self.assertEqual(self.excluded(), {})

    def test_remove_takes_the_phone_out_and_reports_the_ones_that_were_not_there(self):
        ep.add(A, ['600000000'], 'test')

        result = ep.remove(A, ['600 00 00 00', '600000001'])

        self.assertEqual((result.removed, result.not_listed), (1, ['34600000001']))
        self.assertEqual(self.excluded(), {})

    def test_the_lookup_works_with_more_phones_than_one_batch(self):
        ep.add(A, ['600000000'], 'test')
        many = ['34%d' % (610000000 + i) for i in range(1300)] + [EXCLUDED]

        self.assertEqual(ep.excluded_among(A, many), {EXCLUDED})

    def test_list_returns_phone_reason_and_moment(self):
        ep.add(A, ['600000000'], 'test', now=D(2030, 1, 2, 3, 4))

        self.assertEqual(ep.list_excluded(A), [(EXCLUDED, 'test', D(2030, 1, 2, 3, 4))])


class TestGradualRollout(ExcludedListTestCase):

    def test_excluded_clients_are_not_in_the_ranking_nor_in_the_universe(self):
        shared = self.add_client([month_ago(m) for m in range(1, 8)], phone=EXCLUDED)  # el "más frecuente" por mucho
        real = [self.add_client([month_ago(1)]) for _ in range(3)]
        ep.add(A, [EXCLUDED], 'salon')

        ranking = [s.client_id for s in rr.frequency_ranking(A, ROLLOUT_NOW)]
        result = rr.advance(A, 25, now=ROLLOUT_NOW)

        self.assertNotIn(shared.id, ranking)
        self.assertEqual(ranking, [c.id for c in real])
        self.assertEqual((result.universe, result.target), (3, 1))  # el 25 % se calcula sobre los clientes reales
        self.assertNotIn(EXCLUDED, self.enrolled())

    def test_without_the_list_the_shared_phone_would_take_the_first_place(self):
        shared = self.add_client([month_ago(m) for m in range(1, 8)], phone=EXCLUDED)
        self.add_client([month_ago(1)])

        self.assertEqual(self.ranking()[0], shared.id)

    def test_the_other_locals_list_does_not_apply(self):
        self.add_client([month_ago(1)], phone=EXCLUDED)
        ep.add(B, [EXCLUDED], 'salon')

        self.assertEqual(len(self.ranking()), 1)

    def test_allow_does_not_enroll_an_excluded_phone_and_says_so(self):
        self.add_client([month_ago(1)], phone=EXCLUDED)
        normal = self.add_client([month_ago(1)])
        ep.add(A, [EXCLUDED], 'salon')

        result = rr.allow(A, ['600000000', normal.phone_norm], now=ROLLOUT_NOW)

        self.assertEqual((result.added, result.excluded), (1, [EXCLUDED]))
        self.assertEqual(set(self.enrolled()), {normal.phone_norm})

    def test_removing_a_phone_from_the_list_brings_it_back_as_a_client(self):
        shared = self.add_client([month_ago(1)], phone=EXCLUDED)
        ep.add(A, [EXCLUDED], 'salon')
        self.assertEqual(self.ranking(), [])

        ep.remove(A, [EXCLUDED])

        self.assertEqual(self.ranking(), [shared.id])  # el enlace reserva-cliente se había conservado


class TestSweep(SweepTestCase):

    def setUp(self):
        super().setUp()
        self.client = self.add_client('34600000000')
        db.session.commit()

    def exclude(self, local_id=A, phone='600000000'):
        ep.add(local_id, [phone], 'salon')

    def test_in_all_mode_an_excluded_phone_still_gets_its_email_reminder(self):
        self.exclude()

        stats = self.run_sweep()

        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0].channel, 'email')
        self.assertEqual(stats.created, 1)

    def test_in_allowlist_mode_an_excluded_phone_gets_nothing_even_if_it_was_enrolled(self):
        self.update_settings(rollout_mode='allowlist')
        db.session.add(ReminderEnrollmentModel(client_id=self.client.id, channel='email', source='allowlist', datetime_created=CREATED))
        db.session.commit()
        self.exclude()

        self.run_sweep()

        self.assertEqual((self.rows(), self.queued), ([], []))

    def test_in_allowlist_mode_the_same_enrolled_phone_not_excluded_does_get_its_reminder(self):
        self.update_settings(rollout_mode='allowlist')
        db.session.add(ReminderEnrollmentModel(client_id=self.client.id, channel='email', source='allowlist', datetime_created=CREATED))
        db.session.commit()

        self.run_sweep()

        self.assertEqual(len(self.rows()), 1)

    def link_two_bookings(self, second_accepts):
        """La reserva de partida y otra de OTRA persona con el mismo teléfono, posterior y con otra decisión."""
        BookingModelRows = type(self.booking)
        BookingModelRows.query.update({'client_id': self.client.id})
        other = self.add_booking(email='otra@example.com', start=datetime.datetime(2030, 7, 20, 9, 0),
                                 created=datetime.datetime(2030, 5, 25, 9, 0), consent=second_accepts, client_id=self.client.id)
        db.session.commit()
        return other

    def test_a_decision_of_another_person_on_the_same_phone_does_not_apply_to_an_excluded_phone(self):
        self.link_two_bookings(second_accepts=False)
        self.exclude()

        self.run_sweep()

        self.assertEqual([r.booking_id for r in self.rows()], [self.booking.id])

    def test_the_same_situation_in_a_normal_phone_is_stopped_by_the_latest_decision(self):
        self.link_two_bookings(second_accepts=False)

        self.run_sweep()

        self.assertEqual(self.rows(), [])

    def test_a_booking_that_did_not_accept_gets_nothing_in_an_excluded_phone(self):
        ReminderConsentModel.query.update({'accepted': False})
        db.session.commit()
        self.exclude()

        self.run_sweep()

        self.assertEqual(self.rows(), [])

    def test_adding_the_phone_to_the_list_does_not_create_extra_rows(self):
        self.exclude()

        self.run_sweep()
        self.run_sweep()

        self.assertEqual(ReminderModel.query.count(), 1)


class TestScript(ExcludedListTestCase):

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('excluded_phones_script', Path(__file__).resolve().parents[2] / 'scripts' / 'excluded_phones.py')
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)

    def run_cli(self, *argv):
        return self.script.run(self.script.parse_args(list(argv)))

    def test_writing_needs_yes_or_dry_run(self):
        with self.assertRaises(ep.ExcludedPhoneError):
            self.run_cli('add', '--local', A, '--reason', 'test', '--phone', '600000000')

    def test_add_list_and_remove(self):
        out = self.run_cli('add', '--local', A, '--reason', 'salon', '--phone', '611 22 33 44', '--phone', '666666666', '--yes')
        self.assertIn('añadidos ahora', out)
        listing = self.run_cli('list', '--local', A)
        self.assertIn('excluidos en %s: 2' % A, listing)
        self.assertNotIn('611223344', listing)  # enmascarado por defecto
        self.assertIn('34611223344', self.run_cli('list', '--local', A, '--show-phones'))

        out = self.run_cli('remove', '--local', A, '--phone', '666666666', '--yes')
        self.assertIn('quitados:   1', out)
        self.assertEqual(set(self.excluded()), {'34611223344'})

    def test_dry_run_shows_what_it_would_do_and_writes_nothing(self):
        out = self.run_cli('add', '--local', A, '--reason', 'test', '--phone', '600000000', '--dry-run')

        self.assertIn('MODO PRUEBA', out)
        self.assertEqual(self.excluded(), {})

    def test_the_reason_is_mandatory_on_the_command_line(self):
        with self.assertRaises(SystemExit):
            self.script.parse_args(['add', '--local', A, '--phone', '600000000', '--yes'])


if __name__ == '__main__':
    unittest.main()
