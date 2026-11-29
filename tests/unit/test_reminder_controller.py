"""Reglas puras del recordatorio de reserva (helpers/ReminderController.py). Sin BD, Redis ni Celery."""
import datetime
import unittest
from unittest import mock

import pytz

from helpers import ReminderController as rc
from helpers.ReminderController import BookingInfo, ClientInfo, ReminderSettings

LOCATION = 'Europe/Madrid'
MADRID = pytz.timezone(LOCATION)
T = datetime.time
D = datetime.datetime


def aware(*args):
    return MADRID.localize(D(*args))


def utc_naive(moment):
    """Instante consciente de zona -> datetime ingenuo en UTC, como se guarda `activated_at`."""
    return moment.astimezone(pytz.utc).replace(tzinfo=None)


def settings(**overrides):
    base = dict(location=LOCATION, enabled=True, activated_at=D(2030, 1, 1), rollout_mode=rc.ROLLOUT_ALL,
                quiet_start=T(21, 0), quiet_end=T(8, 0))
    base.update(overrides)
    return ReminderSettings(**base)


def booking(**overrides):
    base = dict(status='C', datetime_init=D(2030, 6, 11, 12, 0), datetime_created=D(2030, 6, 1, 9, 0),
                opt_in=True, email='client@example.com', phone='34600000000')
    base.update(overrides)
    return BookingInfo(**base)


NOW = aware(2030, 6, 10, 12, 0)  # exactamente 24 h antes de la cita de `booking()`


class TestComputeSendAt(unittest.TestCase):
    def test_default_is_24_hours_before(self):
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 12, 0), settings()), aware(2030, 6, 10, 12, 0))

    def test_configurable_hours_before(self):
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 12, 0), settings(hours_before=2)), aware(2030, 6, 11, 10, 0))
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 12, 0), settings(hours_before=48)), aware(2030, 6, 9, 12, 0))

    def test_result_is_timezone_aware_in_the_local_zone(self):
        result = rc.compute_send_at(D(2030, 6, 11, 12, 0), settings())

        self.assertIsNotNone(result.utcoffset())
        self.assertEqual(result.utcoffset(), datetime.timedelta(hours=2))

    def test_send_time_inside_quiet_hours_moves_back_to_quiet_start_of_previous_day(self):
        # cita a las 03:00 -> 24 h antes = 03:00 -> silencio 21:00-08:00 -> 21:00 del día anterior a ese
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 3, 0), settings()), aware(2030, 6, 9, 21, 0))

    def test_send_time_in_the_evening_part_of_quiet_hours_moves_back_to_the_same_day_start(self):
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 22, 30), settings()), aware(2030, 6, 10, 21, 0))

    def test_send_time_outside_quiet_hours_is_unchanged(self):
        self.assertEqual(rc.compute_send_at(D(2030, 6, 11, 12, 30), settings()), aware(2030, 6, 10, 12, 30))

    def test_spring_forward_uses_real_elapsed_hours(self):
        # 28-mar-2027 02:00 -> 03:00 en Madrid: 24 h reales antes de las 10:00 CEST son las 09:00 CET del día 27
        result = rc.compute_send_at(D(2027, 3, 28, 10, 0), settings(quiet_start=None, quiet_end=None))

        self.assertEqual(result, aware(2027, 3, 27, 9, 0))

    def test_fall_back_uses_real_elapsed_hours(self):
        result = rc.compute_send_at(D(2027, 10, 31, 10, 0), settings(quiet_start=None, quiet_end=None))

        self.assertEqual(result, aware(2027, 10, 30, 11, 0))

    def test_without_dst_change_wall_clock_time_is_the_same(self):
        result = rc.compute_send_at(D(2027, 7, 15, 10, 0), settings(quiet_start=None, quiet_end=None))

        self.assertEqual(result, aware(2027, 7, 14, 10, 0))

    def test_crossing_midnight_backwards(self):
        result = rc.compute_send_at(D(2030, 6, 11, 0, 30), settings(quiet_start=None, quiet_end=None, hours_before=1))

        self.assertEqual(result, aware(2030, 6, 10, 23, 30))


class TestQuietHours(unittest.TestCase):
    def quiet(self, moment, start=T(21, 0), end=T(8, 0)):
        return rc.is_quiet(moment, start, end, LOCATION)

    def test_crossing_midnight_boundaries(self):
        self.assertTrue(self.quiet(aware(2030, 6, 10, 21, 0)))  # el inicio está dentro
        self.assertTrue(self.quiet(aware(2030, 6, 10, 23, 59)))
        self.assertTrue(self.quiet(aware(2030, 6, 10, 0, 0)))
        self.assertTrue(self.quiet(aware(2030, 6, 10, 7, 59)))
        self.assertFalse(self.quiet(aware(2030, 6, 10, 8, 0)))  # el final está fuera
        self.assertFalse(self.quiet(aware(2030, 6, 10, 20, 59)))

    def test_not_crossing_midnight(self):
        self.assertTrue(self.quiet(aware(2030, 6, 10, 14, 0), T(13, 0), T(15, 0)))
        self.assertTrue(self.quiet(aware(2030, 6, 10, 13, 0), T(13, 0), T(15, 0)))
        self.assertFalse(self.quiet(aware(2030, 6, 10, 15, 0), T(13, 0), T(15, 0)))
        self.assertFalse(self.quiet(aware(2030, 6, 10, 12, 59), T(13, 0), T(15, 0)))

    def test_null_means_no_quiet_hours(self):
        self.assertFalse(self.quiet(aware(2030, 6, 10, 3, 0), None, None))

    def test_evaluates_in_the_local_zone_not_in_utc(self):
        utc_moment = pytz.utc.localize(D(2030, 6, 10, 19, 30))  # 21:30 en Madrid (verano)

        self.assertTrue(self.quiet(utc_moment))

    def test_adjust_never_moves_forward(self):
        for hour in range(24):
            moment = aware(2030, 6, 10, hour, 15)
            self.assertLessEqual(rc.adjust_to_quiet(moment, T(21, 0), T(8, 0), LOCATION), moment)

    def test_adjust_non_crossing_window(self):
        result = rc.adjust_to_quiet(aware(2030, 6, 10, 14, 0), T(13, 0), T(15, 0), LOCATION)

        self.assertEqual(result, aware(2030, 6, 10, 13, 0))

    def test_quiet_end_after_waits_until_the_end_of_the_window(self):
        self.assertEqual(rc.quiet_end_after(aware(2030, 6, 10, 23, 0), T(21, 0), T(8, 0), LOCATION),
                         aware(2030, 6, 11, 8, 0))
        self.assertEqual(rc.quiet_end_after(aware(2030, 6, 10, 3, 0), T(21, 0), T(8, 0), LOCATION),
                         aware(2030, 6, 10, 8, 0))

    def test_quiet_end_after_outside_the_window_returns_the_same_moment(self):
        moment = aware(2030, 6, 10, 12, 0)

        self.assertEqual(rc.quiet_end_after(moment, T(21, 0), T(8, 0), LOCATION), moment)

    def test_can_send_now_is_false_during_quiet_hours(self):
        self.assertFalse(rc.can_send_now(aware(2030, 6, 10, 23, 0), settings()))
        self.assertTrue(rc.can_send_now(aware(2030, 6, 10, 12, 0), settings()))
        self.assertTrue(rc.can_send_now(aware(2030, 6, 10, 23, 0), settings(quiet_start=None, quiet_end=None)))


class TestDueAndMinimum(unittest.TestCase):
    def test_due_is_the_later_of_send_at_and_creation(self):
        self.assertEqual(rc.compute_due_at(D(2030, 6, 11, 12, 0), D(2030, 6, 1, 9, 0), settings()),
                         aware(2030, 6, 10, 12, 0))
        self.assertEqual(rc.compute_due_at(D(2030, 6, 11, 12, 0), D(2030, 6, 10, 18, 0), settings()),
                         aware(2030, 6, 10, 18, 0))

    def test_minimum_minutes_boundaries(self):
        init = D(2030, 6, 11, 12, 0)
        s = settings()

        self.assertTrue(rc.is_too_late(init, aware(2030, 6, 11, 11, 1), s))  # faltan 59
        self.assertFalse(rc.is_too_late(init, aware(2030, 6, 11, 11, 0), s))  # faltan 60
        self.assertFalse(rc.is_too_late(init, aware(2030, 6, 11, 10, 59), s))  # faltan 61

    def test_minutes_left_is_negative_for_past_appointments(self):
        self.assertLess(rc.minutes_left(D(2030, 6, 11, 12, 0), aware(2030, 6, 11, 13, 0), LOCATION), 0)


class TestConsent(unittest.TestCase):
    def test_default_is_false_when_the_payload_has_no_field(self):
        self.assertFalse(rc.booking_opt_in_from_payload(None))

    def test_only_an_explicit_true_counts(self):
        self.assertTrue(rc.booking_opt_in_from_payload(True))
        for value in (False, 'true', 1, 'yes', ''):
            self.assertFalse(rc.booking_opt_in_from_payload(value))

    def test_booking_default_is_not_opted_in(self):
        self.assertFalse(BookingInfo(status='C', datetime_init=D(2030, 1, 1), datetime_created=D(2029, 1, 1)).opt_in)

    def test_last_explicit_decision_wins(self):
        client = ClientInfo(opt_in=True)

        self.assertFalse(rc.apply_consent_decision(client, False).opt_in)
        self.assertTrue(rc.apply_consent_decision(ClientInfo(opt_in=False), True).opt_in)

    def test_a_checked_box_never_lifts_a_block(self):
        client = ClientInfo(opt_in=False, email_blocked=True, phone_blocked=True)

        result = rc.apply_consent_decision(client, True)

        self.assertTrue(result.email_blocked)
        self.assertTrue(result.phone_blocked)
        self.assertTrue(rc.is_blocked('email', result))
        self.assertTrue(rc.is_blocked('whatsapp', result))

    def test_has_consent_reasons(self):
        self.assertIsNone(rc.has_consent(booking(), ClientInfo()))
        self.assertEqual(rc.has_consent(booking(opt_in=False), ClientInfo()), rc.NOT_ELIGIBLE_BOOKING_OPT_OUT)
        self.assertEqual(rc.has_consent(booking(), ClientInfo(opt_in=False)), rc.NOT_ELIGIBLE_CLIENT_OPT_OUT)

    def test_blocks_are_not_a_consent_matter(self):
        self.assertIsNone(rc.has_consent(booking(), ClientInfo(email_blocked=True, phone_blocked=True)))

    def test_block_is_per_channel(self):
        client = ClientInfo(email_blocked=True)

        self.assertTrue(rc.is_blocked('email', client))
        self.assertFalse(rc.is_blocked('whatsapp', client))
        self.assertTrue(rc.is_blocked('whatsapp', ClientInfo(phone_blocked=True)))
        self.assertFalse(rc.is_blocked('email', ClientInfo(phone_blocked=True)))


class TestResolveChannel(unittest.TestCase):
    EXPLICIT = ClientInfo(opt_in=True, opt_in_text='Quiero recordatorios')

    def test_email_local_uses_email(self):
        result = rc.resolve_channel(settings(channel='email'), booking(), self.EXPLICIT, {'email', 'whatsapp'})

        self.assertEqual(result, rc.CHANNEL_EMAIL)

    def test_whatsapp_local_with_enrollment_explicit_consent_and_phone_uses_whatsapp(self):
        result = rc.resolve_channel(settings(channel='whatsapp', rollout_mode='allowlist'), booking(),
                                    self.EXPLICIT, {'email', 'whatsapp'})

        self.assertEqual(result, rc.CHANNEL_WHATSAPP)

    def test_whatsapp_local_without_whatsapp_enrollment_falls_back_to_email(self):
        result = rc.resolve_channel(settings(channel='whatsapp', rollout_mode='allowlist'), booking(),
                                    self.EXPLICIT, {'email'})

        self.assertEqual(result, rc.CHANNEL_EMAIL)

    def test_whatsapp_without_explicit_consent_text_falls_back_to_email(self):
        result = rc.resolve_channel(settings(channel='whatsapp'), booking(), ClientInfo(opt_in=True), set())

        self.assertEqual(result, rc.CHANNEL_EMAIL)

    def test_whatsapp_without_phone_falls_back_to_email(self):
        result = rc.resolve_channel(settings(channel='whatsapp'), booking(phone=None), self.EXPLICIT, set())

        self.assertEqual(result, rc.CHANNEL_EMAIL)

    def test_no_email_and_no_whatsapp_gives_none(self):
        result = rc.resolve_channel(settings(channel='whatsapp'), booking(email=None, phone=None), self.EXPLICIT, set())

        self.assertIsNone(result)

    def test_email_not_enrolled_in_allowlist_gives_none(self):
        result = rc.resolve_channel(settings(rollout_mode='allowlist'), booking(), self.EXPLICIT, set())

        self.assertIsNone(result)

    def test_blocked_email_does_not_stop_whatsapp(self):
        client = ClientInfo(opt_in=True, opt_in_text='Quiero recordatorios', email_blocked=True)

        result = rc.resolve_channel(settings(channel='whatsapp'), booking(), client, set())

        self.assertEqual(result, rc.CHANNEL_WHATSAPP)

    def test_blocked_phone_does_not_stop_email(self):
        client = ClientInfo(opt_in=True, opt_in_text='Quiero recordatorios', phone_blocked=True)

        result = rc.resolve_channel(settings(channel='whatsapp'), booking(), client, set())

        self.assertEqual(result, rc.CHANNEL_EMAIL)

    def test_blocked_email_on_an_email_local_gives_none(self):
        self.assertIsNone(rc.resolve_channel(settings(), booking(), ClientInfo(email_blocked=True), set()))

    def test_email_block_does_not_affect_a_different_phone_owner(self):
        # el email del formulario es de otra persona: su baja no bloquea el teléfono de la reserva
        client = ClientInfo(opt_in=True, opt_in_text='Quiero recordatorios', email_blocked=True)

        self.assertFalse(rc.is_blocked('whatsapp', client))

    def test_empty_email_is_not_a_destination(self):
        self.assertIsNone(rc.resolve_channel(settings(), booking(email=''), ClientInfo(), set()))


class TestEligibility(unittest.TestCase):
    def reason(self, b=None, client=None, s=None, now=NOW, system=True, enrolled=frozenset({'email'})):
        return rc.eligibility_reason(b or booking(), client or ClientInfo(), s or settings(), now, system, enrolled)

    def test_confirmed_future_consented_booking_is_eligible(self):
        self.assertIsNone(self.reason())
        self.assertTrue(rc.is_eligible(booking(), ClientInfo(), settings(), NOW, True, {'email'}))

    def test_system_switch_off_disables_every_local(self):
        self.assertEqual(self.reason(system=False), rc.NOT_ELIGIBLE_SYSTEM_DISABLED)

    def test_local_switch_off(self):
        self.assertEqual(self.reason(s=settings(enabled=False)), rc.NOT_ELIGIBLE_DISABLED)

    def test_system_off_wins_over_local_on(self):
        self.assertEqual(self.reason(s=settings(enabled=True), system=False), rc.NOT_ELIGIBLE_SYSTEM_DISABLED)

    def test_only_confirmed_status(self):
        for status in ('P', 'D', 'X'):
            self.assertEqual(self.reason(b=booking(status=status)), rc.NOT_ELIGIBLE_NOT_CONFIRMED, status)
        self.assertIsNone(self.reason(b=booking(status='C')))

    def test_past_appointment(self):
        self.assertEqual(self.reason(now=aware(2030, 6, 11, 12, 0)), rc.NOT_ELIGIBLE_PAST)
        self.assertEqual(self.reason(now=aware(2030, 6, 11, 13, 0)), rc.NOT_ELIGIBLE_PAST)

    def test_booking_without_opt_in_is_never_eligible(self):
        self.assertEqual(self.reason(b=booking(opt_in=False)), rc.NOT_ELIGIBLE_BOOKING_OPT_OUT)

    def test_client_rejected_or_blocked(self):
        self.assertEqual(self.reason(client=ClientInfo(opt_in=False)), rc.NOT_ELIGIBLE_CLIENT_OPT_OUT)

    def test_blocked_email_on_an_email_local_is_blocked(self):
        self.assertEqual(self.reason(client=ClientInfo(email_blocked=True)), rc.NOT_ELIGIBLE_BLOCKED)

    def test_blocked_phone_does_not_block_an_email_reminder(self):
        self.assertIsNone(self.reason(client=ClientInfo(phone_blocked=True)))

    def test_blocked_email_with_no_other_destination_is_blocked_not_no_destination(self):
        self.assertEqual(self.reason(b=booking(phone=None), client=ClientInfo(email_blocked=True)),
                         rc.NOT_ELIGIBLE_BLOCKED)

    def test_whatsapp_local_with_blocked_phone_still_reaches_email(self):
        s = settings(channel='whatsapp')
        client = ClientInfo(opt_in=True, opt_in_text='Quiero recordatorios', phone_blocked=True)

        self.assertIsNone(self.reason(s=s, client=client))

    def test_client_without_answer_is_eligible_when_the_booking_opted_in(self):
        self.assertIsNone(self.reason(client=ClientInfo(opt_in=None)))

    def test_not_activated_yet(self):
        self.assertEqual(self.reason(s=settings(activated_at=None)), rc.NOT_ELIGIBLE_NOT_ACTIVATED)

    def test_reminder_due_before_activation_is_not_sent(self):
        # vence 10-jun 12:00; el local se activó el 10-jun 13:00 -> no hay ráfaga retroactiva
        s = settings(activated_at=utc_naive(aware(2030, 6, 10, 13, 0)))

        self.assertEqual(self.reason(s=s, now=aware(2030, 6, 10, 14, 0)), rc.NOT_ELIGIBLE_BEFORE_ACTIVATION)

    def test_reminder_due_exactly_at_activation_is_sent(self):
        s = settings(activated_at=utc_naive(aware(2030, 6, 10, 12, 0)))

        self.assertIsNone(self.reason(s=s))

    def test_activation_is_an_absolute_utc_instant_not_local_wall_clock(self):
        # 10:00 UTC son las 12:00 en Madrid (verano): el recordatorio vence a las 12:00 locales, justo en el límite
        self.assertIsNone(self.reason(s=settings(activated_at=D(2030, 6, 10, 10, 0))))
        self.assertEqual(self.reason(s=settings(activated_at=D(2030, 6, 10, 10, 1)), now=aware(2030, 6, 10, 13, 0)),
                         rc.NOT_ELIGIBLE_BEFORE_ACTIVATION)

    def test_booking_created_after_activation_is_sent_even_if_send_at_was_before(self):
        s = settings(activated_at=utc_naive(aware(2030, 6, 10, 13, 0)))
        late = booking(datetime_created=D(2030, 6, 10, 15, 0))

        self.assertIsNone(self.reason(b=late, s=s, now=aware(2030, 6, 10, 15, 30)))

    def test_late_booking_created_with_less_than_24_hours_is_eligible(self):
        late = booking(datetime_created=D(2030, 6, 10, 20, 0))

        self.assertIsNone(self.reason(b=late, now=aware(2030, 6, 10, 20, 5)))

    def test_turning_the_local_off_and_on_resets_the_activation_mark(self):
        s_on_again = settings(activated_at=utc_naive(aware(2030, 6, 10, 18, 0)))  # nueva marca tras reactivar

        self.assertEqual(self.reason(s=s_on_again, now=aware(2030, 6, 10, 19, 0)), rc.NOT_ELIGIBLE_BEFORE_ACTIVATION)

    def test_allowlist_requires_enrollment(self):
        s = settings(rollout_mode='allowlist')

        self.assertEqual(self.reason(s=s, enrolled=frozenset()), rc.NOT_ELIGIBLE_NOT_ENROLLED)
        self.assertIsNone(self.reason(s=s, enrolled=frozenset({'email'})))

    def test_percent_requires_enrollment_and_all_does_not(self):
        self.assertEqual(self.reason(s=settings(rollout_mode='percent'), enrolled=frozenset()),
                         rc.NOT_ELIGIBLE_NOT_ENROLLED)
        self.assertIsNone(self.reason(s=settings(rollout_mode='all'), enrolled=frozenset()))

    def test_no_destination(self):
        self.assertEqual(self.reason(b=booking(email=None)), rc.NOT_ELIGIBLE_NO_DESTINATION)

    def test_two_locals_with_different_settings_are_evaluated_independently(self):
        short = settings(hours_before=2)
        long = settings(hours_before=48)
        init = D(2030, 6, 11, 12, 0)

        self.assertNotEqual(rc.compute_send_at(init, short), rc.compute_send_at(init, long))


class TestShouldSkip(unittest.TestCase):
    INIT = D(2030, 6, 11, 12, 0)

    def skip_reason(self, b=None, client=None, channel='email', now=NOW, start=None):
        return rc.should_skip(b or booking(), client or ClientInfo(), start or self.INIT, channel, now, settings())

    def test_valid_reminder_is_not_skipped(self):
        self.assertIsNone(self.skip_reason())

    def test_cancelled_booking(self):
        self.assertEqual(self.skip_reason(b=booking(status='X')), rc.SKIP_CANCELLED)

    def test_moved_booking(self):
        self.assertEqual(self.skip_reason(start=D(2030, 6, 11, 11, 0)), rc.SKIP_MOVED)

    def test_no_email(self):
        self.assertEqual(self.skip_reason(b=booking(email='')), rc.SKIP_NO_CONTACT)

    def test_whatsapp_channel_needs_a_phone(self):
        self.assertEqual(self.skip_reason(b=booking(phone=None), channel='whatsapp'), rc.SKIP_NO_CONTACT)
        self.assertIsNone(self.skip_reason(channel='whatsapp'))

    def test_client_opts_out_between_selection_and_send(self):
        self.assertEqual(self.skip_reason(client=ClientInfo(opt_in=False)), rc.SKIP_OPTED_OUT)
        self.assertEqual(self.skip_reason(b=booking(opt_in=False)), rc.SKIP_OPTED_OUT)

    def test_blocked_destination_of_the_channel_is_skipped(self):
        self.assertEqual(self.skip_reason(client=ClientInfo(email_blocked=True)), rc.SKIP_BLOCKED)
        self.assertEqual(self.skip_reason(client=ClientInfo(phone_blocked=True), channel='whatsapp'), rc.SKIP_BLOCKED)

    def test_block_of_the_other_channel_does_not_skip(self):
        self.assertIsNone(self.skip_reason(client=ClientInfo(phone_blocked=True)))
        self.assertIsNone(self.skip_reason(client=ClientInfo(email_blocked=True), channel='whatsapp'))

    def test_too_late(self):
        self.assertEqual(self.skip_reason(now=aware(2030, 6, 11, 11, 1)), rc.SKIP_TOO_LATE)
        self.assertIsNone(self.skip_reason(now=aware(2030, 6, 11, 11, 0)))


class TestValidateSettings(unittest.TestCase):
    def valid(self, **overrides):
        raw = {'location': LOCATION, 'enabled': 1}
        raw.update(overrides)
        return rc.validate_settings(raw)

    def test_minimal_valid_settings_take_defaults(self):
        result, errors = self.valid()

        self.assertEqual(errors, [])
        self.assertTrue(result.enabled)
        self.assertEqual((result.channel, result.rollout_mode, result.hours_before, result.min_minutes),
                         ('email', 'allowlist', 24, 60))
        self.assertEqual((result.quiet_start, result.quiet_end), (None, None))  # sin fila de franja = sin franja
        self.assertIsNone(result.activated_at)
        self.assertEqual(result.consent_text, rc.DEFAULT_CONSENT_TEXT)

    def test_a_local_is_off_by_default(self):
        result, _ = rc.validate_settings({'location': LOCATION})

        self.assertFalse(result.enabled)

    def test_consent_text_is_configurable(self):
        self.assertEqual(self.valid(consent_text='Avisadme de mi cita')[0].consent_text, 'Avisadme de mi cita')

    def assert_invalid(self, **overrides):
        result, errors = self.valid(**overrides)
        self.assertIsNone(result, overrides)
        self.assertTrue(errors, overrides)

    def test_unknown_channel(self):
        self.assert_invalid(channel='sms')

    def test_unknown_rollout_mode(self):
        self.assert_invalid(rollout_mode='random')

    def test_percent_out_of_range(self):
        self.assert_invalid(rollout_percent=-1)
        self.assert_invalid(rollout_percent=101)
        self.assertEqual(self.valid(rollout_percent=100)[1], [])
        self.assertEqual(self.valid(rollout_percent=0)[1], [])

    def test_non_positive_hours(self):
        self.assert_invalid(hours_before=-5)
        self.assert_invalid(hours_before=0)

    def test_negative_min_minutes(self):
        self.assert_invalid(min_minutes=-1)
        self.assertEqual(self.valid(min_minutes=0)[1], [])

    def test_incoherent_quiet_window(self):
        self.assert_invalid(quiet_start=T(21, 0), quiet_end=None)
        self.assert_invalid(quiet_start=None, quiet_end=T(8, 0))
        self.assert_invalid(quiet_start=T(9, 0), quiet_end=T(9, 0))

    def test_null_quiet_window_is_valid(self):
        result, errors = self.valid(quiet_start=None, quiet_end=None)

        self.assertEqual(errors, [])
        self.assertIsNone(result.quiet_start)

    def test_consent_text_must_be_a_non_empty_text_of_bounded_length(self):
        for bad in ('', '   ', None, 5, 'x' * (rc.CONSENT_TEXT_MAX_LENGTH + 1)):
            self.assert_invalid(consent_text=bad)
        self.assertEqual(self.valid(consent_text='x' * rc.CONSENT_TEXT_MAX_LENGTH)[1], [])

    def test_unsubscribe_link_is_optional_and_null_by_default(self):
        self.assertIsNone(self.valid()[0].unsubscribe_link)
        self.assertEqual(self.valid(unsubscribe_link=None)[1], [])

    def test_unsubscribe_link_must_be_an_http_url_with_the_token_placeholder(self):
        good = 'https://example.com/recordatorios/baja/abc/{booking_token}'
        self.assertEqual(self.valid(unsubscribe_link=good)[0].unsubscribe_link, good)
        self.assertEqual(self.valid(unsubscribe_link='http://example.com/baja?t={booking_token}')[1], [])
        for bad in ('https://example.com/baja', 'javascript:alert({booking_token})', 'ftp://example.com/{booking_token}',
                    '/baja/{booking_token}', 5, '', 'https://example.com/{booking_token}/' + 'x' * 300):
            self.assert_invalid(unsubscribe_link=bad)

    def test_unknown_location(self):
        self.assert_invalid(location='Mars/Base')

    def test_missing_location(self):
        self.assertIsNone(rc.validate_settings({'enabled': 1})[0])

    def test_booleans_are_not_accepted_as_numbers(self):
        self.assert_invalid(hours_before=True)

    def test_all_errors_are_reported_together(self):
        _, errors = self.valid(channel='sms', rollout_percent=500)

        self.assertEqual(len(errors), 2)


class TestPurity(unittest.TestCase):
    def test_module_does_not_import_db_redis_or_celery(self):
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(rc))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split('.')[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module.split('.')[0])
                imported.update(a.name for a in node.names)

        for forbidden in ('db', 'redis', 'celery', 'celery_app', 'flask', 'models', 'sqlalchemy'):
            self.assertNotIn(forbidden, imported)


if __name__ == '__main__':
    unittest.main()


class TestBookingCreatedLocal(unittest.TestCase):
    """`booking.datetime_created` lo escribe un trigger con `NOW()` del servidor de BD (no es UTC): se pasa a la hora del local."""

    def convert(self, created, location='Europe/Madrid', **kwargs):
        return rc.booking_created_local(created, datetime.datetime(2030, 7, 1, 9, 0), location, **kwargs)

    def test_a_value_in_the_database_zone_is_the_same_wall_clock_in_a_local_of_that_zone(self):
        for created in (datetime.datetime(2030, 6, 1, 10, 30), datetime.datetime(2030, 1, 15, 10, 30)):  # verano e invierno
            self.assertEqual(self.convert(created, database_timezone='Europe/Madrid'), created)

    def test_it_is_converted_when_the_local_is_in_another_zone(self):
        self.assertEqual(self.convert(datetime.datetime(2030, 6, 1, 10, 30), 'Europe/London', database_timezone='Europe/Madrid'),
                         datetime.datetime(2030, 6, 1, 9, 30))

    def test_the_database_zone_is_configurable_and_utc_gets_the_local_offset(self):
        self.assertEqual(self.convert(datetime.datetime(2030, 6, 1, 8, 30), database_timezone='UTC'), datetime.datetime(2030, 6, 1, 10, 30))
        self.assertEqual(self.convert(datetime.datetime(2030, 1, 15, 8, 30), database_timezone='UTC'), datetime.datetime(2030, 1, 15, 9, 30))

    def test_the_default_zone_comes_from_the_configuration(self):
        with mock.patch('globals.DATABASE_TIMEZONE', 'UTC'):
            self.assertEqual(self.convert(datetime.datetime(2030, 6, 1, 8, 30)), datetime.datetime(2030, 6, 1, 10, 30))

    def test_without_a_creation_date_the_fallback_is_used_unconverted(self):
        self.assertEqual(rc.booking_created_local(None, datetime.datetime(2030, 7, 1, 9, 0), 'Europe/Madrid'),
                         datetime.datetime(2030, 7, 1, 9, 0))

    def test_the_ambiguous_hour_at_the_end_of_summer_time_does_not_raise(self):
        self.assertIsInstance(self.convert(datetime.datetime(2030, 10, 27, 2, 30), database_timezone='Europe/Madrid'), datetime.datetime)

