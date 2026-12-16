"""Derecho de supresión (#224): solicitud pública con enlace de un solo uso, endpoint de administrador, qué se borra y qué se conserva.

Lo que se vigila: nada se ejecuta sin confirmar, solo se borra lo del identificador verificado (ni otras personas, ni otros locales, ni una ficha compartida), las reservas
futuras se cancelan y se avisa, la baja de recordatorios sobrevive seudonimizada (y sigue bloqueando), los hechos del almacén se quedan sin datos personales, y todo es
idempotente.
"""
import datetime
import json
from unittest import mock

from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

import globals as g
from app import db
from helpers import ClientDataMap, Erasure, Privacy, WarehouseEtl
from helpers.Privacy import KIND_ERASURE
from helpers.PrivacyKeys import PSEUDONYM_PREFIX
from helpers.ReminderConsentController import blocked_emails_among, is_email_blocked, is_phone_blocked
from helpers.WarehouseEtl import create_schema
from helpers.WarehouseSchema import fact_booking
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.excluded_phone import ExcludedPhoneModel
from models.privacy_request import PrivacyRequestModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.service_booking import ServiceBookingModel
from tests.config_test import config_test, getUrl
from tests.integration.test_privacy_access import EMAIL, PrivacyCase

T0 = datetime.datetime(2030, 1, 1)
TOMORROW = (datetime.datetime.now() + datetime.timedelta(days=2)).date()


class ErasureCase(PrivacyCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(Erasure.WarehouseEtl, 'warehouse_engine', lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        notice = mock.patch('helpers.Erasure.send_cancelled_booking_mail', return_value=True)
        self.notice = notice.start()
        self.addCleanup(notice.stop)
        from models.reminder_catalog import REMINDER_CHANNELS, REMINDER_STATUS_DESCRIPTIONS, ReminderChannelModel, ReminderStatusModel
        for code, description in REMINDER_CHANNELS.items():
            if db.session.get(ReminderChannelModel, code) is None:
                db.session.add(ReminderChannelModel(code=code, description=description))
        for code, description in REMINDER_STATUS_DESCRIPTIONS.items():
            if db.session.get(ReminderStatusModel, code) is None:
                db.session.add(ReminderStatusModel(code=code, description=description))
        db.session.commit()
        db.session.execute(db.text('PRAGMA foreign_keys = ON'))

    def ask_erasure(self, email=EMAIL):
        return self.client.post(getUrl('privacy', 'erasure-request'), data=json.dumps({'local_id': self.local_id, 'email': email}), content_type='application/json')

    def confirm_erasure(self, token):
        return self.client.post(getUrl('privacy', 'erasure-request', 'confirm'), data=json.dumps({'token': token}), content_type='application/json')

    def admin_erase(self, body, token=None):
        headers = {'Authorization': f'Bearer {token or config_test.ADMIN_TOKEN}'} if token != '' else {}
        return self.client.delete(getUrl('admin', 'privacy', 'client'), headers=headers, data=json.dumps(body), content_type='application/json')

    def exists(self, booking_id):
        db.session.expire_all()
        return db.session.get(BookingModel, booking_id) is not None

    def full_person(self, phone='34600111222'):
        """Una persona con reserva pasada, consentimiento, recordatorio, ficha, inscripción, teléfono excluido y baja de recordatorios."""
        client_id = self.add_client(phone)
        booking = self.add_booking(client_id=client_id)
        db.session.add(ReminderConsentModel(booking_id=booking, accepted=True, consent_text='ok', datetime_created=T0))
        db.session.add(ReminderModel(booking_id=booking, appointment_start=T0, channel='email', status='sent', attempts=1, next_attempt_at=T0, datetime_created=T0, datetime_updated=T0))
        db.session.add(ReminderEnrollmentModel(client_id=client_id, channel='email', source='allowlist', datetime_created=T0))
        db.session.add(ExcludedPhoneModel(local_id=self.local_id, phone_norm=phone, reason='prueba', datetime_created=T0))
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm=EMAIL, source='unsubscribe', datetime_created=T0))
        db.session.commit()
        return client_id, booking


class TestPublicErasureFlow(ErasureCase):

    def test_asking_does_not_erase_anything(self):
        client_id, booking = self.full_person()
        self.assertEqual(self.ask_erasure().status_code, 202)
        self.assertTrue(self.exists(booking))
        self.assertIsNotNone(db.session.get(ClientModel, client_id))
        self.assertEqual(PrivacyRequestModel.query.first().kind, 'erasure')

    def test_the_answer_is_identical_with_and_without_data(self):
        self.full_person()
        with_data, without = self.ask_erasure(), self.ask_erasure('nadie@example.com')
        self.assertEqual((with_data.status_code, with_data.json), (without.status_code, without.json))
        self.assertEqual(self.sent.call_count, 1)
        self.assertIn('kind=erasure', self.sent.call_args[0][3])

    def test_opening_the_link_erases_nothing_and_confirming_does(self):
        client_id, booking = self.full_person()
        self.ask_erasure()
        token = self.last_token()
        for _ in range(2):
            self.assertEqual(self.status(token).json['kind'], 'erasure')
        self.assertTrue(self.exists(booking))
        r = self.confirm_erasure(token)
        self.assertEqual((r.status_code, r.json['status'], r.json['bookings'], r.json['clients']), (200, 'erased', 1, 1))
        self.assertFalse(self.exists(booking))
        self.assertIsNone(db.session.get(ClientModel, client_id))

    def test_the_link_works_once_and_a_second_try_is_the_same_404(self):
        self.full_person()
        self.ask_erasure()
        token = self.last_token()
        self.assertEqual(self.confirm_erasure(token).status_code, 200)
        self.assertEqual(self.confirm_erasure(token).status_code, 404)

    def test_an_access_link_cannot_erase_and_an_erasure_link_cannot_download(self):
        self.full_person()
        self.ask()
        access_token = self.last_token()
        self.assertEqual(self.confirm_erasure(access_token).status_code, 404)
        self.assertEqual(self.confirm(access_token).status_code, 200)
        self.sent.reset_mock()
        with mock.patch.object(Privacy, 'LINK_COOLDOWN_MINUTES', 0):
            self.ask_erasure()
        self.assertEqual(self.confirm(self.last_token()).status_code, 404)

    def test_a_phone_never_takes_part_in_an_erasure(self):
        client_id, booking = self.full_person()
        r = self.client.post(getUrl('privacy', 'erasure-request'), data=json.dumps({'local_id': self.local_id, 'email': EMAIL, 'phone': '600111222'}), content_type='application/json')
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.sent.call_count, 0)
        self.assertTrue(self.exists(booking))

    def test_it_is_off_until_enabled(self):
        with mock.patch.object(g, 'PRIVACY_PUBLIC_ENABLED', False):
            self.assertEqual(self.ask_erasure().status_code, 404)
            self.assertEqual(self.confirm_erasure('x' * 30).status_code, 404)

    def test_a_failure_while_erasing_deletes_nothing_and_gives_the_link_back(self):
        client_id, booking = self.full_person()
        self.ask_erasure()
        token = self.last_token()
        with mock.patch('helpers.Erasure.commit', side_effect=RuntimeError('boom')):
            self.assertEqual(self.confirm_erasure(token).status_code, 500)
        self.assertTrue(self.exists(booking))
        self.assertIsNotNone(db.session.get(ClientModel, client_id))
        self.assertEqual(self.status(token).status_code, 200)
        self.assertEqual(self.confirm_erasure(token).status_code, 200)

    def test_afterwards_there_is_nothing_left_to_ask_for(self):
        self.full_person()
        self.ask_erasure()
        self.confirm_erasure(self.last_token())
        self.sent.reset_mock()
        with mock.patch.object(Privacy, 'LINK_COOLDOWN_MINUTES', 0):
            self.ask(EMAIL)
            self.ask_erasure()
        self.assertEqual(self.sent.call_count, 0)  # ni el acceso ni la supresión encuentran nada: la baja seudonimizada ya no se asocia al correo
        self.assertNotIn('Maria', json.dumps([r.client_name for r in BookingModel.query.all()]))


class TestWhatIsErasedAndWhatIsNot(ErasureCase):

    def erase_by_admin(self, **extra):
        return self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True, **extra})

    def test_everything_of_the_person_goes_and_nobody_else_is_touched(self):
        client_id, booking = self.full_person()
        other_client = self.add_client('34699999999')
        other = self.add_booking(email='otra@example.com', phone='699999999', name='Otra', client_id=other_client, hour=12)
        r = self.erase_by_admin()
        self.assertEqual((r.status_code, r.json['status']), (200, 'erased'))
        self.assertEqual((r.json['bookings'], r.json['clients'], r.json['excluded_phones'], r.json['blocklist_pseudonymized']), (1, 1, 0, 1))
        db.session.expire_all()
        self.assertFalse(self.exists(booking))
        for model in (ServiceBookingModel, ReminderConsentModel, ReminderModel):
            self.assertEqual(model.query.filter_by(booking_id=booking).count(), 0, model.__name__)
        self.assertEqual(ReminderEnrollmentModel.query.filter_by(client_id=client_id).count(), 0)
        self.assertEqual(ExcludedPhoneModel.query.count(), 1)  # por correo no se toca: es un ajuste del salón
        self.assertTrue(self.exists(other))
        self.assertIsNotNone(db.session.get(ClientModel, other_client))

    def test_a_shared_client_record_is_not_touched(self):
        shared = self.add_client('34600111222')
        mine = self.add_booking(client_id=shared)
        theirs = self.add_booking(email='hijo@example.com', name='Hijo', client_id=shared, hour=12)
        r = self.erase_by_admin()
        self.assertEqual((r.json['bookings'], r.json['clients']), (1, 0))
        self.assertFalse(self.exists(mine))
        self.assertTrue(self.exists(theirs))
        self.assertIsNotNone(db.session.get(ClientModel, shared))

    def test_the_bookings_of_another_local_are_not_touched(self):
        from models.local import LocalModel
        from models.service import ServiceModel
        from models.work_group import WorkGroupModel
        from models.work_group_worker import WorkGroupWorkerModel
        from models.worker import WorkerModel
        mine = self.add_booking()
        other = LocalModel(id='c' * 32, name='Otro', tlf='600000001', email='otro@example.com', location='Europe/Madrid', password='x')
        group, worker = WorkGroupModel(name='G', local_id=other.id), WorkerModel(name='Eva')
        db.session.add_all([other, group, worker])
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
        service = ServiceModel(name='Corte', duration=30, price=15.0, work_group_id=group.id)
        db.session.add(service)
        db.session.flush()
        init = datetime.datetime(2030, 6, 21, 10)
        theirs = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=30), status_id=self.status_done, client_name='Maria', client_tlf='600111222',
                              client_email=EMAIL, worker_id=worker.id, origin='W')
        db.session.add(theirs)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=service.id, booking_id=theirs.id))
        db.session.commit()
        self.locals.append(other.id)
        self.erase_by_admin()
        self.assertFalse(self.exists(mine))
        self.assertTrue(self.exists(theirs.id))

    def test_the_opt_out_survives_pseudonymized_and_keeps_blocking(self):
        self.full_person()
        self.erase_by_admin()
        row = BlockedEmailModel.query.one()
        self.assertTrue(row.email_norm.startswith(PSEUDONYM_PREFIX))
        self.assertNotIn('maria', row.email_norm)
        self.assertEqual(len(row.email_norm), 69)
        self.assertTrue(is_email_blocked(self.local_id, EMAIL))
        self.assertTrue(is_email_blocked(self.local_id, 'MARIA@example.com'))
        self.assertFalse(is_email_blocked(self.local_id, 'otra@example.com'))
        self.assertEqual(blocked_emails_among(db.session, self.local_id, {EMAIL, 'otra@example.com'}), {EMAIL})

    def test_without_the_key_pseudonymized_opt_outs_fail_safe(self):
        self.full_person()
        self.erase_by_admin()
        with mock.patch.object(g, 'PRIVACY_HMAC_KEY', ''):
            self.assertTrue(is_email_blocked(self.local_id, 'cualquiera@example.com'))  # no se puede comprobar: se trata como bloqueado
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm='plana@example.com', source='staff', datetime_created=T0))
        db.session.commit()
        self.assertTrue(is_email_blocked(self.local_id, 'plana@example.com'))

    def test_without_any_pseudonymized_opt_out_a_missing_key_changes_nothing(self):
        with mock.patch.object(g, 'PRIVACY_HMAC_KEY', ''):
            self.assertFalse(is_email_blocked(self.local_id, 'cualquiera@example.com'))

    def test_a_phone_opt_out_is_pseudonymized_too(self):
        client_id = self.add_client('34600111222')
        self.add_booking(client_id=client_id)
        db.session.add(BlockedPhoneModel(local_id=self.local_id, phone_norm='34600111222', source='stop', datetime_created=T0))
        db.session.commit()
        self.erase_by_admin()
        self.assertTrue(BlockedPhoneModel.query.one().phone_norm.startswith(PSEUDONYM_PREFIX))
        self.assertTrue(is_phone_blocked(self.local_id, '34600111222'))
        self.assertFalse(is_phone_blocked(self.local_id, '34699999999'))

    def test_the_operation_is_idempotent(self):
        self.full_person()
        self.assertEqual(self.erase_by_admin().json['status'], 'erased')
        again = self.erase_by_admin()
        self.assertEqual((again.status_code, again.json['status'], again.json['bookings']), (200, 'no_data', 0))
        self.assertEqual(BlockedEmailModel.query.count(), 1)  # no se vuelve a seudonimizar

    def test_future_bookings_are_cancelled_and_the_client_is_told_before_they_vanish(self):
        future = self.add_booking(day=TOMORROW, status='C')
        seen = {}
        self.notice.side_effect = lambda local, booking, token, **kw: seen.update(status=booking.status.status, email=booking.client_email, exists=self.exists(booking.id)) or True
        r = self.erase_by_admin()
        self.assertEqual((r.json['bookings'], r.json['cancelled_future']), (1, 1))
        self.assertEqual(seen, {'status': 'X', 'email': EMAIL, 'exists': True})  # aviso con la reserva ya cancelada y aún existente
        self.assertFalse(self.exists(future))

    def test_a_past_booking_is_not_announced(self):
        self.add_booking()
        self.erase_by_admin()
        self.notice.assert_not_called()

    def test_a_failing_notice_does_not_stop_the_erasure(self):
        future = self.add_booking(day=TOMORROW, status='C')
        self.notice.return_value = False
        r = self.erase_by_admin()
        self.assertEqual((r.status_code, r.json['cancelled_future']), (200, 1))
        self.assertFalse(self.exists(future))

    def test_by_phone_it_deletes_what_has_that_phone(self):
        client_id = self.add_client('34600111222')
        mine = self.add_booking(client_id=client_id)
        legacy = self.add_booking(email='otro@example.com', hour=12)  # sin ficha: se localiza por teléfono
        elsewhere = self.add_booking(email='z@example.com', phone='699999999', hour=14)
        r = self.admin_erase({'local_id': self.local_id, 'phone': '600111222', 'confirm': True, 'accept_shared': True})
        self.assertEqual((r.json['bookings'], r.json['clients']), (2, 1))
        self.assertFalse(self.exists(mine) or self.exists(legacy))
        self.assertTrue(self.exists(elsewhere))

    def test_the_map_and_the_erasure_cover_the_same_tables(self):
        mapped = {e.table for e in ClientDataMap.entries_with_action('erase', ClientDataMap.Action.DELETE, ClientDataMap.Action.PSEUDONYMIZE)}
        self.assertEqual(Erasure.ERASED_TABLES, mapped)


class TestSharedPhoneAndKeys(ErasureCase):
    """Salvaguardas de la revisión de seguridad: teléfono compartido, clave ausente, ajuste del salón, colisión de seudónimos."""

    def two_people_one_phone(self):
        client_id = self.add_client('34600111222')
        a = self.add_booking(client_id=client_id)
        b = self.add_booking(email='hijo@example.com', name='Hijo', client_id=client_id, hour=12)
        return client_id, a, b

    def test_a_shared_phone_needs_an_explicit_acceptance_and_the_dry_run_shows_it(self):
        _, a, b = self.two_people_one_phone()
        body = {'local_id': self.local_id, 'phone': '600111222'}
        dry = self.admin_erase({**body, 'dry_run': True})
        self.assertEqual((dry.json['bookings'], dry.json['distinct_emails']), (2, 2))
        refused = self.admin_erase({**body, 'confirm': True})
        self.assertEqual(refused.status_code, 422)
        self.assertTrue(self.exists(a) and self.exists(b))
        self.notice.assert_not_called()
        self.assertEqual(self.admin_erase({**body, 'confirm': True, 'accept_shared': True}).status_code, 200)
        self.assertFalse(self.exists(a) or self.exists(b))

    def test_by_phone_the_opt_outs_of_the_erased_emails_are_pseudonymized_too(self):
        client_id = self.add_client('34600111222')
        self.add_booking(client_id=client_id)
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm=EMAIL, source='unsubscribe', datetime_created=T0))
        db.session.commit()
        self.admin_erase({'local_id': self.local_id, 'phone': '600111222', 'confirm': True})
        self.assertTrue(BlockedEmailModel.query.one().email_norm.startswith(PSEUDONYM_PREFIX))
        self.assertTrue(is_email_blocked(self.local_id, EMAIL))

    def test_by_phone_an_email_that_still_has_other_bookings_keeps_its_opt_out_in_the_clear(self):
        client_id = self.add_client('34600111222')
        self.add_booking(client_id=client_id)
        self.add_booking(phone='699999999', hour=12)  # el mismo correo, otro teléfono y sin ficha: no se borra
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm=EMAIL, source='unsubscribe', datetime_created=T0))
        db.session.commit()
        self.admin_erase({'local_id': self.local_id, 'phone': '600111222', 'confirm': True})
        self.assertEqual(BlockedEmailModel.query.one().email_norm, EMAIL)

    def test_by_phone_the_excluded_number_is_removed(self):
        client_id = self.add_client('34600111222')
        self.add_booking(client_id=client_id)
        db.session.add(ExcludedPhoneModel(local_id=self.local_id, phone_norm='34600111222', reason='prueba', datetime_created=T0))
        db.session.commit()
        r = self.admin_erase({'local_id': self.local_id, 'phone': '600111222', 'confirm': True})
        self.assertEqual(r.json['excluded_phones'], 1)
        self.assertEqual(ExcludedPhoneModel.query.count(), 0)

    def test_without_the_key_nothing_is_touched(self):
        client_id, booking = self.full_person()
        future = self.add_booking(day=TOMORROW, hour=15, status='C')
        with mock.patch.object(g, 'PRIVACY_HMAC_KEY', ''):
            r = self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        self.assertEqual(r.status_code, 503)
        self.assertTrue(self.exists(booking) and self.exists(future))
        self.assertEqual(db.session.get(BookingModel, future).status.status, 'C')
        self.notice.assert_not_called()
        self.assertEqual(PrivacyRequestModel.query.count(), 0)

    def test_without_the_key_the_public_link_is_not_even_consumed(self):
        self.full_person()
        self.ask_erasure()
        token = self.last_token()
        with mock.patch.object(g, 'PRIVACY_HMAC_KEY', ''):
            self.assertEqual(self.confirm_erasure(token).status_code, 503)
        self.assertEqual(self.status(token).status_code, 200)
        self.assertEqual(self.confirm_erasure(token).status_code, 200)

    def test_if_the_pseudonym_already_exists_the_clear_row_is_dropped_instead_of_failing(self):
        from helpers.PrivacyKeys import pseudonym
        self.full_person()
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm=pseudonym(self.local_id, 'email', EMAIL), source='unsubscribe', datetime_created=T0))
        db.session.commit()
        self.assertEqual(self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True}).status_code, 200)
        self.assertEqual(BlockedEmailModel.query.count(), 1)
        self.assertTrue(BlockedEmailModel.query.one().email_norm.startswith(PSEUDONYM_PREFIX))

    def test_the_warehouse_copy_in_a_request_is_a_single_pass(self):
        self.add_booking()
        engine = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        create_schema(engine)
        self.addCleanup(engine.dispose)
        with mock.patch.object(Erasure.WarehouseEtl, 'warehouse_engine', lambda: engine), mock.patch.object(Erasure.WarehouseEtl, 'run_etl') as run:
            self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        self.assertEqual(run.call_args.kwargs.get('max_batches'), 1)


class TestAdminErasure(ErasureCase):

    def test_it_needs_an_admin_token(self):
        body = {'local_id': self.local_id, 'email': EMAIL, 'confirm': True}
        self.assertEqual(self.admin_erase(body, token='').status_code, 401)
        self.assertEqual(self.admin_erase(body, token=self.a.refresh_token).status_code, 403)

    def test_it_refuses_to_delete_without_confirmation(self):
        booking = self.add_booking()
        r = self.admin_erase({'local_id': self.local_id, 'email': EMAIL})
        self.assertEqual(r.status_code, 422)
        self.assertTrue(self.exists(booking))

    def test_the_dry_run_writes_nothing_and_sends_nothing(self):
        client_id, booking = self.full_person()
        future = self.add_booking(day=TOMORROW, hour=15, status='C')
        r = self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'dry_run': True})
        self.assertEqual((r.status_code, r.json['status'], r.json['bookings'], r.json['cancelled_future']), (200, 'dry_run', 2, 1))
        self.assertTrue(self.exists(booking) and self.exists(future))
        self.assertTrue(BlockedEmailModel.query.one().email_norm == EMAIL)
        self.assertEqual(db.session.get(BookingModel, future).status.status, 'C')
        self.notice.assert_not_called()
        self.assertEqual(PrivacyRequestModel.query.count(), 0)

    def test_it_leaves_a_record_without_the_identifier(self):
        self.full_person()
        self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        row = PrivacyRequestModel.query.one()
        self.assertEqual((row.kind, row.channel, row.status), ('erasure', 'admin', 'completed'))
        self.assertIsNotNone(row.admin_token_id)
        self.assertNotIn('maria', json.dumps({c.name: str(getattr(row, c.name)) for c in row.__table__.columns}).lower())

    def test_validation(self):
        for body in ({'local_id': self.local_id, 'confirm': True}, {'local_id': self.local_id, 'email': EMAIL, 'phone': '600111222', 'confirm': True}):
            self.assertEqual(self.admin_erase(body).status_code, 422)
        self.assertEqual(self.admin_erase({'local_id': 'nope', 'email': EMAIL, 'confirm': True}).status_code, 404)

    def test_the_log_has_no_personal_data(self):
        from tests.unit.log_support import capture_logs
        self.full_person()
        with capture_logs() as logs:
            self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
            raw, done = logs.raw(), logs.entries(event='privacy.erasure_done')
        for secret in ('maria@example.com', 'Maria Lopez', '600111222', 'Con prisa'):
            self.assertNotIn(secret, raw)
        self.assertTrue(done)


class TestWarehouse(ErasureCase):

    def setUp(self):
        super().setUp()
        self.dw = create_engine('sqlite://', poolclass=StaticPool, connect_args={'check_same_thread': False})
        create_schema(self.dw)
        self.addCleanup(self.dw.dispose)
        patcher = mock.patch.object(Erasure.WarehouseEtl, 'warehouse_engine', lambda: self.dw)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_PAUSE_MS', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def facts(self):
        with self.dw.connect() as conn:
            return conn.execute(select(fact_booking)).all()

    def test_the_facts_stay_marked_and_hold_no_personal_data(self):
        client_id, booking = self.full_person()
        r = self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        self.assertEqual(r.json['status'], 'erased')
        facts = self.facts()
        self.assertEqual([(f.booking_id, f.status, f.source_deleted) for f in facts], [(booking, 'D', True)])
        dump = json.dumps([[str(v) for v in f] for f in facts]).lower()
        for secret in ('maria', 'example.com', '600111222', 'con prisa'):
            self.assertNotIn(secret, dump)

    def test_the_reconciliation_does_not_turn_an_erased_booking_into_a_cancelled_one(self):
        self.add_booking(day=datetime.date.today() - datetime.timedelta(days=3))
        self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        with self.dw.begin() as conn:
            WarehouseEtl.reconcile_deleted(conn, datetime.date.today())
        self.assertEqual([f.status for f in self.facts()], ['D'])

    def test_a_cancelled_future_booking_is_copied_as_cancelled(self):
        self.add_booking(day=TOMORROW, status='C')
        self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        self.assertEqual([(f.status, f.source_deleted) for f in self.facts()], [('X', True)])

    def test_a_warehouse_failure_does_not_prevent_the_erasure(self):
        booking = self.add_booking()
        with mock.patch.object(Erasure.WarehouseEtl, 'run_etl', side_effect=RuntimeError('dw down')):
            r = self.admin_erase({'local_id': self.local_id, 'email': EMAIL, 'confirm': True})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.exists(booking))
