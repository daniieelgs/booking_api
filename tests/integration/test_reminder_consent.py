"""Consentimiento y baja de los recordatorios (F1.4): casilla en el POST de la reserva, texto de la casilla, cliente por
teléfono, bloqueo por email y baja con el token de la reserva (incluido el token de otro local)."""
import datetime
import json
from unittest import mock

from flask_testing import TestCase

from app import create_app, db
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local_reminder_settings import DEFAULT_CONSENT_TEXT, LocalReminderSettingsModel
from models.reminder_consent import ReminderConsentModel
from tests.config_test import config_test, getUrl, setParams
from tests.configure_local_base import configure

PHONE = '600 000 000'
PHONE_NORM = '34600000000'


class ReminderConsentTestCase(TestCase):
    system_enabled = True

    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        patcher = mock.patch('globals.REMINDER_ENABLED', self.system_enabled)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.create_all()
        config_test.config(db=db)
        self.local = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1)
        self.locals = list(self.local.locals)
        self.local_id = self.local.local['id']
        self.slot = 0

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def booking_data(self, **overrides):
        opening = self.local.timetable[0]['opening_time']
        day = (datetime.datetime.now() + datetime.timedelta(days=1 + self.slot)).strftime('%Y-%m-%d')
        self.slot += 1
        data = {'client_name': 'Client Test', 'client_tlf': PHONE, 'client_email': 'Client@Example.com',
                'datetime_init': f'{day} {opening}', 'services_ids': [self.local.services[0]['id']]}
        data.update(overrides)
        return data

    def post_booking(self, **overrides):
        r = self.client.post(getUrl('booking', 'local', self.local_id), data=json.dumps(self.booking_data(**overrides)),
                             content_type='application/json')
        return r

    def create_booking(self, **overrides):
        r = self.post_booking(**overrides)
        self.assertEqual(r.status_code, 201, r.json)
        return r.json['booking']['id'], r.json['session_token']

    def set_settings(self, **fields):
        db.session.add(LocalReminderSettingsModel(local_id=self.local_id, datetime_created=datetime.datetime.utcnow(),
                                                  datetime_updated=datetime.datetime.utcnow(), **fields))
        db.session.commit()

    def consent_of(self, booking_id):
        db.session.expire_all()
        return ReminderConsentModel.query.filter_by(booking_id=booking_id).first()

    def unsubscribe(self, token, local_id=None):
        return self.client.post(setParams(getUrl('reminder', 'local', local_id or self.local_id, 'unsubscribe'),
                                          session=token), content_type='application/json')


class TestBookingOptIn(ReminderConsentTestCase):

    def test_without_the_field_no_decision_is_recorded(self):
        booking_id, _ = self.create_booking()

        self.assertIsNone(self.consent_of(booking_id))

    def test_true_records_an_accepting_decision(self):
        booking_id, _ = self.create_booking(reminder_opt_in=True)

        consent = self.consent_of(booking_id)
        self.assertIs(consent.accepted, True)

    def test_false_records_an_explicit_refusal(self):
        booking_id, _ = self.create_booking(reminder_opt_in=False)

        self.assertIs(self.consent_of(booking_id).accepted, False)

    def test_a_non_boolean_value_is_rejected_and_creates_nothing(self):
        r = self.post_booking(reminder_opt_in='yes please')

        self.assertEqual(r.status_code, 422)
        self.assertEqual(BookingModel.query.count(), 0)

    def test_the_decision_keeps_a_copy_of_the_default_text_when_the_local_has_no_settings(self):
        booking_id, _ = self.create_booking(reminder_opt_in=True)

        self.assertEqual(self.consent_of(booking_id).consent_text, DEFAULT_CONSENT_TEXT)

    def test_the_decision_keeps_a_copy_of_the_configured_text_even_if_it_changes_later(self):
        self.set_settings(consent_text='Avisadme de mi cita por email')
        booking_id, _ = self.create_booking(reminder_opt_in=True)

        LocalReminderSettingsModel.query.update({'consent_text': 'Otro texto'})
        db.session.commit()

        self.assertEqual(self.consent_of(booking_id).consent_text, 'Avisadme de mi cita por email')

    def test_the_text_comes_from_the_server_never_from_the_client(self):
        self.set_settings(consent_text='Texto del local')

        r = self.post_booking(reminder_opt_in=True, consent_text='Texto inventado')

        self.assertEqual(r.status_code, 422)  # el campo no existe en el contrato

    def test_each_booking_has_its_own_decision(self):
        first, _ = self.create_booking(reminder_opt_in=True)
        second, _ = self.create_booking(reminder_opt_in=False)

        self.assertEqual((self.consent_of(first).accepted, self.consent_of(second).accepted), (True, False))

    def test_the_opt_in_does_not_leak_into_the_booking_response_or_the_booking_row(self):
        r = self.post_booking(reminder_opt_in=True)

        self.assertNotIn('reminder_opt_in', r.json['booking'])
        self.assertFalse([c for c in BookingModel.__table__.columns.keys() if c.startswith('reminder')])


class TestStaffBookingOptIn(ReminderConsentTestCase):
    """`POST /booking` (backoffice): el personal registra lo que le ha dicho el cliente."""

    def staff_booking(self, **overrides):
        return self.client.post(getUrl('booking'), headers={'Authorization': f'Bearer {self.local.refresh_token}'},
                                data=json.dumps(self.booking_data(**overrides)), content_type='application/json')

    def test_true_records_an_accepting_decision_and_links_the_client(self):
        r = self.staff_booking(reminder_opt_in=True)

        self.assertEqual(r.status_code, 201, r.json)
        self.assertIs(self.consent_of(r.json['id']).accepted, True)
        self.assertEqual(db.session.get(ClientModel, db.session.get(BookingModel, r.json['id']).client_id).phone_norm, PHONE_NORM)

    def test_without_the_field_no_decision_is_recorded(self):
        r = self.staff_booking()

        self.assertEqual(r.status_code, 201, r.json)
        self.assertIsNone(self.consent_of(r.json['id']))


class TestClientLink(ReminderConsentTestCase):

    def test_booking_is_linked_to_a_client_created_from_the_normalized_phone(self):
        booking_id, _ = self.create_booking()

        db.session.expire_all()
        client = ClientModel.query.one()
        self.assertEqual((client.local_id, client.phone_norm), (self.local_id, PHONE_NORM))
        self.assertEqual(db.session.get(BookingModel, booking_id).client_id, client.id)

    def test_the_same_phone_in_another_format_reuses_the_client(self):
        first, _ = self.create_booking(client_tlf='600000000')
        second, _ = self.create_booking(client_tlf='+34600000000')

        db.session.expire_all()
        self.assertEqual(ClientModel.query.count(), 1)
        self.assertEqual(db.session.get(BookingModel, first).client_id, db.session.get(BookingModel, second).client_id)

    def test_a_different_phone_is_a_different_client(self):
        self.create_booking(client_tlf='600000000')
        self.create_booking(client_tlf='611111111')

        self.assertEqual(ClientModel.query.count(), 2)

    def test_the_link_is_created_even_without_the_checkbox(self):
        booking_id, _ = self.create_booking()

        db.session.expire_all()
        self.assertIsNotNone(db.session.get(BookingModel, booking_id).client_id)

    def test_a_phone_that_is_not_usable_leaves_the_booking_without_client_but_keeps_the_decision(self):
        booking_id, _ = self.create_booking(client_tlf='912345678', reminder_opt_in=True)  # fijo

        db.session.expire_all()
        self.assertIsNone(db.session.get(BookingModel, booking_id).client_id)
        self.assertEqual(ClientModel.query.count(), 0)
        self.assertIs(self.consent_of(booking_id).accepted, True)


class TestReminderFailuresNeverBreakABooking(ReminderConsentTestCase):

    def test_an_error_registering_the_reminder_data_still_creates_the_booking(self):
        with mock.patch('helpers.ReminderConsentController.resolve_client', side_effect=RuntimeError('boom')):
            r = self.post_booking(reminder_opt_in=True)

        self.assertEqual(r.status_code, 201)
        db.session.expire_all()
        booking = db.session.get(BookingModel, r.json['booking']['id'])
        self.assertIsNotNone(booking)
        self.assertIsNone(booking.client_id)


class TestConsentInfoEndpoint(ReminderConsentTestCase):

    def get_info(self, local_id=None):
        return self.client.get(getUrl('reminder', 'local', local_id or self.local_id, 'consent'),
                               content_type='application/json')

    def test_without_settings_reminders_are_off_and_the_default_text_is_returned(self):
        r = self.get_info()

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json, {'reminders_enabled': False, 'consent_text': DEFAULT_CONSENT_TEXT})

    def test_settings_with_enabled_false_are_off(self):
        self.set_settings(enabled=False, consent_text='Mi texto')

        self.assertEqual(self.get_info().json, {'reminders_enabled': False, 'consent_text': 'Mi texto'})

    def test_enabled_local_returns_its_text(self):
        self.set_settings(enabled=True, consent_text='Mi texto')

        self.assertEqual(self.get_info().json, {'reminders_enabled': True, 'consent_text': 'Mi texto'})

    def test_unknown_local_is_404(self):
        self.assertEqual(self.get_info('f' * 32).status_code, 404)

    def test_the_endpoint_is_public_and_leaks_nothing_else(self):
        self.set_settings(enabled=True)

        self.assertEqual(set(self.get_info().json), {'reminders_enabled', 'consent_text'})


class TestUnsubscribe(ReminderConsentTestCase):

    def test_unsubscribe_blocks_only_the_email_of_the_booking(self):
        _, token = self.create_booking(reminder_opt_in=True)

        r = self.unsubscribe(token)

        self.assertEqual(r.status_code, 204)
        blocked = BlockedEmailModel.query.one()
        self.assertEqual((blocked.local_id, blocked.email_norm, blocked.source),
                         (self.local_id, 'client@example.com', 'unsubscribe'))
        self.assertEqual(BlockedPhoneModel.query.count(), 0)  # el teléfono no se toca

    def test_unsubscribe_does_not_touch_the_client_or_the_consent(self):
        booking_id, token = self.create_booking(reminder_opt_in=True)

        self.unsubscribe(token)

        self.assertEqual(ClientModel.query.count(), 1)
        self.assertIs(self.consent_of(booking_id).accepted, True)

    def test_unsubscribing_twice_is_fine_and_stores_one_row(self):
        _, token = self.create_booking()

        self.assertEqual(self.unsubscribe(token).status_code, 204)
        self.assertEqual(self.unsubscribe(token).status_code, 204)
        self.assertEqual(BlockedEmailModel.query.count(), 1)

    def test_the_block_applies_to_the_address_whatever_its_case_or_booking(self):
        _, token = self.create_booking(client_email='Ana@Example.COM')
        self.create_booking(client_email='ana@example.com')

        self.unsubscribe(token)

        self.assertEqual(BlockedEmailModel.query.one().email_norm, 'ana@example.com')

    def test_a_block_wins_over_a_later_checkbox(self):
        _, token = self.create_booking(reminder_opt_in=True)
        self.unsubscribe(token)

        second, _ = self.create_booking(reminder_opt_in=True)

        self.assertIs(self.consent_of(second).accepted, True)  # la casilla se guarda...
        self.assertEqual(BlockedEmailModel.query.count(), 1)  # ...pero el bloqueo sigue y no se levanta solo

    def test_no_token_is_400(self):
        r = self.client.post(getUrl('reminder', 'local', self.local_id, 'unsubscribe') + '?session=', content_type='application/json')

        self.assertEqual(r.status_code, 400)

    def test_missing_session_parameter_is_422(self):
        r = self.client.post(getUrl('reminder', 'local', self.local_id, 'unsubscribe'), content_type='application/json')

        self.assertEqual(r.status_code, 422)

    def test_garbage_token_is_refused_and_blocks_nothing(self):
        r = self.unsubscribe('not-a-token')

        self.assertEqual(r.status_code, 401)
        self.assertEqual(BlockedEmailModel.query.count(), 0)

    def test_a_token_of_another_local_cannot_unsubscribe_there(self):
        _, token = self.create_booking()
        other = self.client.post(getUrl('local'), data=json.dumps({
            'name': 'Other-Local', 'tlf': '987654321', 'email': 'other@test.com', 'address': 'Other Address',
            'postal_code': '11111', 'village': 'Other Village', 'province': 'Other Province',
            'location': 'Europe/Madrid'}), headers={'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'},
            content_type='application/json')
        self.assertEqual(other.status_code, 201)
        self.locals.append(other.json['local']['id'])

        r = self.unsubscribe(token, local_id=other.json['local']['id'])

        self.assertEqual(r.status_code, 403)
        self.assertEqual(BlockedEmailModel.query.count(), 0)

    def test_a_get_does_not_unsubscribe(self):
        _, token = self.create_booking()

        r = self.client.get(setParams(getUrl('reminder', 'local', self.local_id, 'unsubscribe'), session=token))

        self.assertEqual(r.status_code, 405)
        self.assertEqual(BlockedEmailModel.query.count(), 0)


class TestSystemSwitchOff(ReminderConsentTestCase):
    """Con `REMINDER_ENABLED` apagado (el secundario) la casilla y el consentimiento funcionan igual que en el primario:
    ese interruptor gobierna el envío, y el ajuste del local vive en la BD compartida (#187)."""
    system_enabled = False

    def test_the_info_endpoint_follows_the_local_setting(self):
        self.set_settings(enabled=True, consent_text='Mi texto')

        r = self.client.get(getUrl('reminder', 'local', self.local_id, 'consent'), content_type='application/json')

        self.assertEqual(r.json, {'reminders_enabled': True, 'consent_text': 'Mi texto'})

    def test_the_info_endpoint_says_off_when_the_local_has_it_disabled(self):
        self.set_settings(enabled=False, consent_text='Mi texto')

        r = self.client.get(getUrl('reminder', 'local', self.local_id, 'consent'), content_type='application/json')

        self.assertEqual(r.json, {'reminders_enabled': False, 'consent_text': 'Mi texto'})

    def test_a_booking_with_the_checkbox_records_the_consent_and_is_linked_to_its_client(self):
        self.set_settings(enabled=True, consent_text='Mi texto')
        booking_id, _ = self.create_booking(reminder_opt_in=True)

        db.session.expire_all()
        consent = self.consent_of(booking_id)
        self.assertEqual((consent.accepted, consent.consent_text), (True, 'Mi texto'))
        self.assertEqual(db.session.get(BookingModel, booking_id).client_id, ClientModel.query.one().id)


class PhoneChangeHelpers(ReminderConsentTestCase):

    def update_data(self, booking_id, **overrides):
        r = self.client.get(setParams(getUrl('booking', booking_id)), headers={'Authorization': f'Bearer {self.local.refresh_token}'})
        booking = r.json
        data = {'client_name': booking['client_name'], 'client_email': booking['client_email'],
                'client_tlf': booking['client_tlf'], 'datetime_init': booking['datetime_init'].replace('T', ' '),
                'services_ids': [self.local.services[0]['id']]}
        data.update(overrides)
        return data

    def put_user(self, token, **data):
        return self.client.put(setParams(getUrl('booking'), session=token), data=json.dumps(data),
                               content_type='application/json')

    def client_of(self, booking_id):
        db.session.expire_all()
        return db.session.get(BookingModel, booking_id).client_id

    def phones(self):
        return {c.phone_norm for c in ClientModel.query}


class TestPhoneChangeOnUpdate(PhoneChangeHelpers):
    """Modificar una reserva (después de crearla) deja `client_id` al día con el teléfono nuevo."""

    def test_user_put_with_a_new_phone_moves_the_booking_to_the_new_client(self):
        booking_id, token = self.create_booking(client_tlf='600000000')
        first = self.client_of(booking_id)

        r = self.put_user(token, **self.update_data(booking_id, client_tlf='611111111'))

        self.assertEqual(r.status_code, 200, r.json)
        self.assertNotEqual(self.client_of(booking_id), first)
        self.assertEqual(self.phones(), {'34600000000', '34611111111'})

    def test_admin_put_with_a_new_phone_moves_the_booking(self):
        booking_id, _ = self.create_booking(client_tlf='600000000')

        r = self.client.put(getUrl('booking', booking_id), data=json.dumps(self.update_data(booking_id, client_tlf='622222222', new_status='C')),
                            headers={'Authorization': f'Bearer {self.local.refresh_token}'}, content_type='application/json')

        self.assertEqual(r.status_code, 200, r.json)
        db.session.expire_all()
        self.assertEqual(ClientModel.query.get(self.client_of(booking_id)).phone_norm, '34622222222')

    def test_patch_with_a_new_phone_moves_the_booking(self):
        booking_id, token = self.create_booking(client_tlf='600000000')

        r = self.client.patch(setParams(getUrl('booking'), session=token), data=json.dumps({'client_tlf': '633333333'}),
                              content_type='application/json')

        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(ClientModel.query.get(self.client_of(booking_id)).phone_norm, '34633333333')

    def test_the_same_phone_in_another_format_keeps_the_client(self):
        booking_id, token = self.create_booking(client_tlf='600000000')
        first = self.client_of(booking_id)

        self.put_user(token, **self.update_data(booking_id, client_tlf='+34600000000'))

        self.assertEqual(self.client_of(booking_id), first)
        self.assertEqual(ClientModel.query.count(), 1)

    def test_an_update_that_does_not_touch_the_phone_keeps_the_client(self):
        booking_id, token = self.create_booking(client_tlf='600000000')
        first = self.client_of(booking_id)

        self.put_user(token, **self.update_data(booking_id, client_name='Otro Nombre'))

        self.assertEqual(self.client_of(booking_id), first)

    def test_a_phone_that_is_not_usable_unlinks_the_booking(self):
        booking_id, token = self.create_booking(client_tlf='600000000')

        self.put_user(token, **self.update_data(booking_id, client_tlf='912345678'))

        self.assertIsNone(self.client_of(booking_id))

    def test_the_consent_of_the_booking_is_kept_when_the_phone_changes(self):
        booking_id, token = self.create_booking(client_tlf='600000000', reminder_opt_in=True)

        self.put_user(token, **self.update_data(booking_id, client_tlf='611111111'))

        self.assertIs(self.consent_of(booking_id).accepted, True)


class TestPhoneChangeWithTheSystemOff(PhoneChangeHelpers):
    system_enabled = False

    def test_the_client_link_follows_a_phone_change_even_while_the_system_is_off(self):
        booking_id, token = self.create_booking(client_tlf='600000000')
        first = self.client_of(booking_id)

        self.put_user(token, **self.update_data(booking_id, client_tlf='611111111'))

        self.assertNotEqual(self.client_of(booking_id), first)
        self.assertEqual(self.phones(), {'34600000000', '34611111111'})


class TestStaffBooking(ReminderConsentTestCase):

    def test_a_booking_created_by_the_local_is_linked_to_its_client(self):
        data = self.booking_data(client_tlf='600000000')

        r = self.client.post(getUrl('booking'), data=json.dumps(data),
                             headers={'Authorization': f'Bearer {self.local.refresh_token}'}, content_type='application/json')

        self.assertEqual(r.status_code, 201, r.json)
        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, r.json['id']).client_id, ClientModel.query.one().id)

    def test_a_booking_created_by_the_admin_token_is_linked_to_its_client(self):
        data = self.booking_data(client_tlf='600000000')
        data['worker_id'] = self.local.workers[0]['id']

        r = self.client.post(getUrl('booking', 'admin'), data=json.dumps(data),
                             headers={'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'}, content_type='application/json')

        self.assertEqual(r.status_code, 201, r.json)
        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, r.json['booking']['id']).client_id, ClientModel.query.one().id)
