"""Derecho de acceso (#223): solicitud pública, enlace de un solo uso, informe ZIP y endpoint de administrador.

Lo que se vigila: la respuesta es idéntica con y sin datos, el enlace no se gasta al abrirlo, caduca y no se reutiliza, el informe solo trae lo del identificador
verificado (nada de otras personas, otros locales ni teléfonos compartidos), no se escribe nada con datos personales en disco y el registro no guarda el correo.
"""
import datetime
import io
import json
import re
import zipfile
from unittest import mock

from flask_testing import TestCase

import globals as g
from app import create_app, db
from helpers import Privacy, RateLimit
from helpers.Privacy import KIND_ACCESS, RESOLVERS
from helpers.PrivacyDelivery import render_email
from models.booking import BookingModel
from models.client import ClientModel
from models.local_settings import LocalSettingsModel
from models.blocked_email import BlockedEmailModel
from models.privacy_request import PrivacyRequestModel
from models.reminder_consent import ReminderConsentModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from tests.config_test import config_test, getUrl
from tests.configure_local_base import configure

EMAIL = 'maria@example.com'
PAGE = 'https://example.test/privacidad'


class PrivacyCase(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.a = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1)
        self.locals = list(self.a.locals)
        self.local_id = self.a.local['id']
        self.other_local_id = self.a.locals[1] if len(self.a.locals) > 1 else None
        self.service = self.a.services[0]['id']
        self.worker = self.a.workers[0]['id']
        for name, value in (('PRIVACY_PUBLIC_ENABLED', True), ('PRIVACY_HMAC_KEY', 'k' * 32), ('PRIVACY_LINK_TTL_HOURS', 72),
                            ('PRIVACY_RATE_IP_PER_HOUR', 100), ('PRIVACY_RATE_ID_PER_DAY', 100)):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_pages(self.local_id, PAGE, PAGE)
        sender = mock.patch('helpers.PrivacyDelivery.mail_local_sender', return_value=True)
        self.sent = sender.start()
        self.addCleanup(sender.stop)
        RateLimit.reset_memory()
        self.status_done = StatusModel.query.filter_by(status='D').first().id

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    # ---- ayudas ----

    def set_pages(self, local_id, access, erasure):
        settings = LocalSettingsModel.query.filter_by(local_id=local_id).first()
        settings.privacy_access_url, settings.privacy_erasure_url = access, erasure
        db.session.commit()

    def add_booking(self, email=EMAIL, phone='600111222', name='Maria Lopez', comment='Con prisa', local_id=None, client_id=None, day=datetime.date(2030, 6, 20), hour=10, status='D'):
        init = datetime.datetime.combine(day, datetime.time(hour))
        worker, service = self.worker, self.service
        if local_id and local_id != self.local_id:
            raise AssertionError('Use add_booking_in_other_local')
        booking = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=30), status_id=StatusModel.query.filter_by(status=status).first().id, client_name=name, client_tlf=phone,
                               client_email=email, comment=comment, worker_id=worker, client_id=client_id, origin='W')
        db.session.add(booking)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=service, booking_id=booking.id))
        db.session.commit()
        return booking.id

    def add_client(self, phone='34600111222'):
        client = ClientModel(local_id=self.local_id, phone_norm=phone, datetime_created=datetime.datetime(2030, 1, 1))
        db.session.add(client)
        db.session.commit()
        return client.id

    def ask(self, email=EMAIL, **extra):
        return self.client.post(getUrl('privacy', 'access-request'), data=json.dumps({'local_id': self.local_id, 'email': email, **extra}), content_type='application/json')

    def last_token(self):
        body = self.sent.call_args[0][3]
        match = re.search(r'token=([A-Za-z0-9_\-]+)', body)
        self.assertIsNotNone(match, body)
        return match.group(1)

    def confirm(self, token):
        return self.client.post(getUrl('privacy', 'access-request', 'confirm'), data=json.dumps({'token': token}), content_type='application/json')

    def status(self, token):
        return self.client.post(getUrl('privacy', 'link-status'), data=json.dumps({'token': token}), content_type='application/json')

    def open_zip(self, response):
        self.assertEqual(response.status_code, 200, response.data[:200])
        self.assertEqual(response.mimetype, 'application/zip')
        return zipfile.ZipFile(io.BytesIO(response.data))

    def report(self, response):
        return json.loads(self.open_zip(response).read('datos.json'))


class TestPublicRequest(PrivacyCase):

    def test_it_is_off_until_enabled(self):
        with mock.patch.object(g, 'PRIVACY_PUBLIC_ENABLED', False):
            self.assertEqual(self.ask().status_code, 404)
            self.assertEqual(self.status('x' * 30).status_code, 404)
            self.assertEqual(self.confirm('x' * 30).status_code, 404)

    def test_the_answer_is_identical_with_and_without_data(self):
        self.add_booking()
        with_data, without = self.ask(EMAIL), self.ask('nadie@example.com')
        self.assertEqual((with_data.status_code, with_data.json), (without.status_code, without.json))
        self.assertEqual(with_data.status_code, 202)
        self.assertEqual(self.sent.call_count, 1)  # solo salió el de la persona con datos

    def test_the_email_goes_only_to_the_address_asked_for(self):
        self.add_booking()
        self.ask(EMAIL)
        self.assertEqual(self.sent.call_args[0][1], EMAIL)
        self.assertIn(PAGE + '#kind=access&amp;token=', self.sent.call_args[0][3])  # `&amp;`: es un atributo HTML

    def test_the_address_is_matched_ignoring_case_and_spaces(self):
        self.add_booking(email='  Maria@Example.com ')
        self.ask('MARIA@example.com')
        self.assertEqual(self.sent.call_count, 1)

    def test_an_address_without_bookings_but_with_an_unsubscribe_still_counts_as_data(self):
        db.session.add(BlockedEmailModel(local_id=self.local_id, email_norm=EMAIL, source='unsubscribe', datetime_created=datetime.datetime(2030, 1, 1)))
        db.session.commit()
        self.ask(EMAIL)
        self.assertEqual(self.sent.call_count, 1)

    def test_the_honeypot_gets_the_same_answer_and_does_nothing(self):
        self.add_booking()
        r = self.ask(website='http://spam.example')
        self.assertEqual(self.sent.call_count, 0)
        self.assertEqual(PrivacyRequestModel.query.count(), 0)
        self.assertEqual((r.status_code, r.json), (202, self.ask('nadie@example.com').json))

    def test_an_unknown_local_gets_the_same_answer_and_nothing_is_sent(self):
        self.add_booking()
        r = self.client.post(getUrl('privacy', 'access-request'), data=json.dumps({'local_id': 'nope', 'email': EMAIL}), content_type='application/json')
        self.assertEqual(r.status_code, 202)
        self.assertEqual(self.sent.call_count, 0)

    def test_validation(self):
        for body in ({'local_id': self.local_id}, {'local_id': self.local_id, 'email': 'no-es-un-correo'}, {'local_id': self.local_id, 'phone': '600111222'},
                     {'local_id': self.local_id, 'email': EMAIL, 'phone': '12'}, {'email': EMAIL}):
            with self.subTest(body=body):
                r = self.client.post(getUrl('privacy', 'access-request'), data=json.dumps(body), content_type='application/json')
                self.assertEqual(r.status_code, 422, r.json)
        self.assertEqual(self.sent.call_count, 0)

    def test_without_configuration_it_answers_503_and_sends_nothing(self):
        self.add_booking()
        with mock.patch.object(g, 'PRIVACY_HMAC_KEY', ''):
            self.assertEqual(self.ask().status_code, 503)
        self.assertEqual(self.sent.call_count, 0)

    def test_a_local_without_its_page_sends_nothing_and_answers_the_same_202(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        self.set_pages(self.local_id, None, None)
        answer = self.ask()
        self.assertEqual(answer.status_code, 202)
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'not_configured')
        self.assertEqual(self.sent.call_count, 0)
        self.assertEqual(PrivacyRequestModel.query.count(), 0)  # ni siquiera se registra la solicitud

    def test_the_local_email_page_is_used_with_its_title_as_subject_and_escaped_values(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        template = '<html><head><title>Tus datos &amp; mas</title></head><body>{local_name}|{ttl_hours}|{contact_email}|<a href="{link}">x</a></body></html>'
        with mock.patch('helpers.PrivacyDelivery.load_local_page', return_value=template):
            self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'sent')
        args = self.sent.call_args.args
        self.assertEqual(args[2], 'Tus datos & mas')  # el asunto es el <title>
        self.assertIn('|72|', args[3])
        self.assertIn('<a href="https://example.test/privacidad#kind=access&amp;token=', args[3])
        self.assertNotIn('{link}', args[3])

    def test_a_local_page_without_the_link_marker_falls_back_to_the_default_email(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        with mock.patch('helpers.PrivacyDelivery.load_local_page', return_value='<html><title>x</title>sin enlace</html>'):
            self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'sent')
        args = self.sent.call_args.args
        self.assertEqual(args[2], 'Tu solicitud de acceso a tus datos personales')
        self.assertIn('#kind=access&amp;token=', args[3])

    def test_without_a_local_page_the_default_email_is_sent(self):
        from helpers.PrivacyDelivery import load_local_page
        self.assertIsNone(load_local_page(self.local_id, KIND_ACCESS))

    def test_each_kind_uses_its_own_page_of_the_local(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        self.set_pages(self.local_id, 'https://sublime.test/descargar', 'https://sublime.test/eliminar')
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'sent')
        with mock.patch.object(Privacy, 'LINK_COOLDOWN_MINUTES', 0):
            self.assertEqual(process_link_request(self.local_id, 'erasure', EMAIL), 'sent')
        bodies = [call.args[3] for call in self.sent.call_args_list]
        self.assertIn('https://sublime.test/descargar#kind=access&amp;token=', bodies[0])
        self.assertIn('https://sublime.test/eliminar#kind=erasure&amp;token=', bodies[1])

    def test_the_address_limit_is_silent_and_the_answer_stays_the_same(self):
        self.add_booking()
        with mock.patch.object(Privacy, 'LINK_COOLDOWN_MINUTES', 0), mock.patch.object(g, 'PRIVACY_RATE_ID_PER_DAY', 2):
            answers = [self.ask() for _ in range(4)]
        self.assertEqual({(r.status_code, json.dumps(r.json)) for r in answers}, {(202, json.dumps(answers[0].json))})  # nunca un 429 por correo
        self.assertEqual(self.sent.call_count, 2)  # pero solo salieron los del cupo diario

    def test_repeated_requests_within_the_cooldown_send_one_link(self):
        self.add_booking()
        for _ in range(3):
            self.assertEqual(self.ask().status_code, 202)
        self.assertEqual(self.sent.call_count, 1)

    def test_a_task_retry_does_not_duplicate_the_link(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'sent')
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'recent')
        self.assertEqual(self.sent.call_count, 1)

    def test_a_retry_after_a_failed_send_does_send(self):
        from helpers.PrivacyDelivery import process_link_request
        self.add_booking()
        self.sent.return_value = False
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'failed')
        self.sent.return_value = True
        self.assertEqual(process_link_request(self.local_id, KIND_ACCESS, EMAIL), 'sent')

    def test_the_link_goes_to_the_verified_address_not_to_the_raw_text(self):
        self.add_booking()
        self.ask('MARIA@Example.COM')
        self.assertEqual(self.sent.call_args[0][1], EMAIL)

    def test_an_address_that_only_looks_alike_gets_nothing(self):
        self.add_booking(email='kim@example.com')
        for lookalike in ('Kim@example.com', 'kim@exámple.com', 'kim@example.com x'):
            with self.subTest(lookalike=lookalike):
                self.ask(lookalike)
        self.assertEqual(self.sent.call_count, 0)
        self.assertEqual(Privacy.fold_email('KIM@Example.com'), 'Kim@example.com')  # el signo Kelvin no se convierte en una `k` ASCII
        self.assertEqual(Privacy.fold_email('  Kim@Example.COM '), 'kim@example.com')

    def test_the_ip_key_groups_ipv6_by_64(self):
        from resources.privacy import _ip_key
        self.assertEqual(_ip_key('2001:db8:1:2::1'), _ip_key('2001:db8:1:2:ffff::9'))
        self.assertNotEqual(_ip_key('2001:db8:1:2::1'), _ip_key('2001:db8:1:3::1'))
        self.assertEqual(_ip_key('203.0.113.7'), '203.0.113.7')

    def test_the_rate_limit_by_ip_applies_across_addresses(self):
        with mock.patch.object(g, 'PRIVACY_RATE_IP_PER_HOUR', 2):
            codes = [self.ask(f'p{i}@example.com').status_code for i in range(3)]
        self.assertEqual(codes, [202, 202, 429])

    def test_the_limiter_fails_closed_when_redis_fails(self):
        with mock.patch('helpers.RateLimit.is_redis_test_mode', return_value=False), mock.patch('helpers.RateLimit.create_redis_connection', side_effect=RuntimeError('down')):
            verdict = RateLimit.hit('privacy-ip', '1.2.3.4', 10, 3600)
            self.assertEqual((verdict.allowed, verdict.unavailable), (False, True))
            self.assertEqual(self.ask().status_code, 503)

    def test_the_registry_never_stores_the_address(self):
        self.add_booking()
        self.ask(EMAIL)
        self.ask('nadie@example.com')
        rows = PrivacyRequestModel.query.all()
        self.assertEqual(sorted(r.status for r in rows), ['no_data', 'sent'])
        for row in rows:
            dump = json.dumps({c.name: str(getattr(row, c.name)) for c in row.__table__.columns})
            self.assertNotIn('maria', dump.lower())
            self.assertNotIn('nadie', dump.lower())
            self.assertEqual(len(row.identifier_hmac), 64)
        self.assertEqual(PrivacyRequestModel.query.filter_by(status='no_data').first().identifier_enc, None)

    def test_the_log_has_no_address(self):
        from tests.unit.log_support import capture_logs
        self.add_booking()
        with capture_logs() as logs:
            self.ask(EMAIL)
            raw = logs.raw()
        self.assertNotIn('maria@example.com', raw)
        self.assertNotIn(self.last_token(), raw)

    def test_a_failed_send_leaves_no_live_link(self):
        self.add_booking()
        self.sent.return_value = False
        self.ask()
        row = PrivacyRequestModel.query.first()
        self.assertEqual((row.status, row.token_hash, row.identifier_enc), ('failed', None, None))

    def test_the_email_escapes_the_name_of_the_local(self):
        body = render_email('<script>alert(1)</script>', KIND_ACCESS, 'https://x.test/p#kind=access&token=abc')
        self.assertNotIn('<script>', body)
        self.assertIn('&lt;script&gt;', body)


class TestOneTimeLink(PrivacyCase):

    def request_link(self):
        self.add_booking()
        self.ask()
        return self.last_token()

    def test_opening_the_link_does_not_consume_it(self):
        token = self.request_link()
        for _ in range(3):
            r = self.status(token)
            self.assertEqual((r.status_code, r.json['kind']), (200, 'access'))
        self.assertEqual(self.confirm(token).status_code, 200)

    def test_it_works_once(self):
        token = self.request_link()
        self.assertEqual(self.confirm(token).status_code, 200)
        self.assertEqual(self.confirm(token).status_code, 404)
        self.assertEqual(self.status(token).status_code, 404)
        row = PrivacyRequestModel.query.first()
        self.assertEqual((row.status, row.token_hash, row.identifier_enc), ('completed', None, None))
        self.assertIsNotNone(row.datetime_completed)

    def test_it_expires(self):
        token = self.request_link()
        PrivacyRequestModel.query.update({'datetime_expires': datetime.datetime.utcnow() - datetime.timedelta(minutes=1)})
        db.session.commit()
        self.assertEqual(self.status(token).status_code, 404)
        self.assertEqual(self.confirm(token).status_code, 404)

    def test_it_lasts_the_configured_hours(self):
        with mock.patch.object(g, 'PRIVACY_LINK_TTL_HOURS', 1):
            token = self.request_link()
        row = PrivacyRequestModel.query.first()
        self.assertLess(row.datetime_expires - datetime.datetime.utcnow(), datetime.timedelta(hours=1, minutes=1))
        self.assertEqual(self.status(token).status_code, 200)

    def test_a_made_up_token_is_the_same_404(self):
        self.request_link()
        r = self.confirm('A' * 43)
        self.assertEqual(r.status_code, 404)

    def test_a_link_of_another_kind_does_not_open_the_report(self):
        token = self.request_link()
        PrivacyRequestModel.query.update({'kind': 'erasure'})
        db.session.commit()
        self.assertEqual(self.confirm(token).status_code, 404)

    def test_two_consumptions_in_a_row_only_one_wins(self):
        token = self.request_link()
        first, second = Privacy.consume_link(token, KIND_ACCESS), Privacy.consume_link(token, KIND_ACCESS)
        self.assertIsNotNone(first)
        self.assertEqual(first[1], EMAIL)
        self.assertIsNone(second)

    def test_a_failure_generating_the_report_gives_the_link_back(self):
        token = self.request_link()
        with mock.patch('resources.privacy.report_zip', side_effect=RuntimeError('boom')):
            self.assertEqual(self.confirm(token).status_code, 500)
        self.assertEqual(self.status(token).status_code, 200)
        self.assertEqual(self.confirm(token).status_code, 200)

    def test_a_link_that_cannot_be_decrypted_is_just_invalid(self):
        token = self.request_link()
        with mock.patch('helpers.Privacy.decrypt_str', side_effect=ValueError('bad key')):
            self.assertEqual(self.confirm(token).status_code, 404)
        self.assertEqual(self.status(token).status_code, 200)  # sigue vivo

    def test_a_database_failure_while_building_the_report_still_gives_the_link_back(self):
        from sqlalchemy.exc import OperationalError
        token = self.request_link()
        with mock.patch('resources.privacy.report_zip', side_effect=OperationalError('select', {}, Exception('db gone'))):
            self.assertEqual(self.confirm(token).status_code, 500)
        self.assertEqual(self.confirm(token).status_code, 200)

    def test_the_purge_clears_the_identifier_of_expired_links(self):
        from helpers.Purge import purge_tokens
        self.request_link()
        PrivacyRequestModel.query.update({'datetime_expires': datetime.datetime.utcnow() - datetime.timedelta(minutes=1)})
        db.session.commit()
        purge_tokens(datetime.datetime.utcnow(), False)
        row = PrivacyRequestModel.query.first()
        self.assertEqual((row.status, row.token_hash, row.identifier_enc), ('expired', None, None))


class TestTheReport(PrivacyCase):

    def download(self, email=EMAIL):
        self.sent.reset_mock()
        self.ask(email)
        return self.report(self.confirm(self.last_token()))

    def test_it_contains_the_booking_and_what_hangs_from_it(self):
        client_id = self.add_client()
        booking = self.add_booking(client_id=client_id)
        db.session.add(ReminderConsentModel(booking_id=booking, accepted=True, consent_text='Quiero recordatorios', datetime_created=datetime.datetime(2030, 6, 1)))
        db.session.commit()
        report = self.download()
        row = report['booking'][0]
        self.assertEqual((row['client_name'], row['client_email'], row['comment'], row['status']), ('Maria Lopez', EMAIL, 'Con prisa', 'D'))
        self.assertEqual(row['services'], [self.a.services[0]['name']])
        self.assertEqual(report['client'][0]['phone_norm'], '6*****22')  # el informe público oculta a medias los teléfonos
        self.assertEqual(row['client_tlf'], '6*****22')
        self.assertEqual(report['reminder_consent'][0]['consent_text'], 'Quiero recordatorios')
        self.assertEqual(len(report['service_booking']), 1)

    def test_it_holds_nothing_of_other_people(self):
        mine = self.add_booking()
        self.add_booking(email='otra@example.com', phone='699999999', name='Otra Persona', comment='secreto ajeno')
        report = self.download()
        self.assertEqual([r['id'] for r in report['booking']], [mine])
        self.assertNotIn('Otra Persona', json.dumps(report))
        self.assertNotIn('secreto ajeno', json.dumps(report))

    def test_it_holds_nothing_of_another_local(self):
        mine = self.add_booking()
        from models.local import LocalModel
        from models.service import ServiceModel
        from models.work_group import WorkGroupModel
        from models.work_group_worker import WorkGroupWorkerModel
        from models.worker import WorkerModel
        other = LocalModel(id='b' * 32, name='Otro', tlf='600000001', email='otro@example.com', location='Europe/Madrid', password='x')
        group, worker = WorkGroupModel(name='G', local_id=other.id), WorkerModel(name='Eva')
        db.session.add_all([other, group, worker])
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
        service = ServiceModel(name='Corte', duration=30, price=15.0, work_group_id=group.id)
        db.session.add(service)
        db.session.flush()
        init = datetime.datetime(2030, 6, 21, 10)
        theirs = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=30), status_id=self.status_done, client_name='Maria Otro Local',
                              client_tlf='600111222', client_email=EMAIL, worker_id=worker.id, origin='W')
        db.session.add(theirs)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=service.id, booking_id=theirs.id))
        db.session.commit()
        self.locals.append(other.id)
        report = self.download()
        self.assertEqual([r['id'] for r in report['booking']], [mine])
        self.assertNotIn('Maria Otro Local', json.dumps(report))

    def test_a_shared_phone_does_not_leak_the_other_holder(self):
        shared = self.add_client('34600111222')
        mine = self.add_booking(client_id=shared)
        self.add_booking(email='hijo@example.com', name='Hijo Lopez', comment='del hijo', client_id=shared, hour=12)
        db.session.commit()
        report = self.download()
        self.assertEqual([r['id'] for r in report['booking']], [mine])
        self.assertNotIn('Hijo Lopez', json.dumps(report))
        self.assertEqual(report['client'], [])  # la ficha es de dos personas: no se entrega
        self.assertEqual(report['reminder_enrollment'], [])

    def test_a_booking_under_another_email_needs_its_own_request(self):
        mine = self.add_booking()
        self.add_booking(email='maria.trabajo@example.com', name='Maria Lopez', hour=12)
        report = self.download()
        self.assertEqual([r['id'] for r in report['booking']], [mine])

    def test_the_zip_has_a_readable_report_and_one_csv_per_table_with_rows(self):
        self.add_booking()
        self.ask()
        archive = self.open_zip(self.confirm(self.last_token()))
        names = set(archive.namelist())
        self.assertTrue({'informe.txt', 'datos.json', 'booking.csv', 'service_booking.csv'} <= names, names)
        text = archive.read('informe.txt').decode('utf-8')
        self.assertIn('derecho de acceso', text)
        self.assertIn('18 meses', text)

    def test_a_name_that_looks_like_a_formula_is_neutralised_in_the_csv(self):
        self.add_booking(name='=HYPERLINK("http://malo.example","clic")', comment='@cmd')
        self.ask()
        archive = self.open_zip(self.confirm(self.last_token()))
        csv_text = archive.read('booking.csv').decode('utf-8-sig')
        self.assertNotIn(',=HYPERLINK', csv_text)
        self.assertIn("'=HYPERLINK", csv_text)
        self.assertIn("'@cmd", csv_text)
        self.assertIn('=HYPERLINK', archive.read('datos.json').decode('utf-8'))  # el JSON conserva el dato tal cual

    def test_the_download_is_not_cached(self):
        self.add_booking()
        self.ask()
        r = self.confirm(self.last_token())
        self.assertEqual(r.headers['Cache-Control'], 'no-store')
        self.assertIn('attachment', r.headers['Content-Disposition'])

    def test_every_exportable_table_of_the_data_map_has_a_resolver(self):
        from helpers import ClientDataMap
        self.assertEqual(set(RESOLVERS), {e.table for e in ClientDataMap.exportable()})

    def test_the_module_never_writes_files(self):
        import inspect
        source = inspect.getsource(Privacy)
        for forbidden in ('tempfile', 'open(', 'os.path', 'shutil', 'NamedTemporaryFile'):
            self.assertNotIn(forbidden, source)


PAST = datetime.date(2020, 3, 10)
OTHER = 'otra@gmail.com'
OTHER_KEY = Privacy.OTHER_EMAILS_KEY


class TestPhoneHint(PrivacyCase):
    """El teléfono opcional del formulario (#223): solo cuenta si consta en una reserva pasada y Hecha de ese correo y no está excluido; si no, se ignora sin avisar."""

    def ask_report(self, phone=None, email=EMAIL):
        self.sent.reset_mock()
        self.ask(email, **({'phone': phone} if phone is not None else {}))
        response = self.confirm(self.last_token())
        return self.open_zip(response)

    def data(self, archive):
        return json.loads(archive.read('datos.json'))

    def whole(self, archive):
        return ' '.join(archive.read(n).decode('utf-8', 'replace') for n in archive.namelist())

    def mine(self, status='D', day=PAST, phone='600111222'):
        return self.add_booking(phone=phone, day=day, status=status)

    def theirs(self, phone='600111222', email=OTHER, **extra):
        return self.add_booking(email=email, phone=phone, name='Otra Persona', comment='secreto ajeno', day=datetime.date(2031, 1, 5), **extra)

    # ---- sin teléfono ----

    def test_without_a_phone_every_phone_of_the_report_is_partly_hidden(self):
        client_id = self.add_client()
        booking = self.mine()
        db.session.get(BookingModel, booking).client_id = client_id
        db.session.commit()
        report = self.data(self.ask_report())
        self.assertEqual(report['booking'][0]['client_tlf'], '6*****22')
        self.assertEqual(report['client'][0]['phone_norm'], '6*****22')
        self.assertNotIn(OTHER_KEY, report)

    # ---- con teléfono válido ----

    def test_a_linked_phone_is_shown_in_full_in_its_own_bookings_only(self):
        self.mine(phone='600111222')
        self.add_booking(phone='699888777', hour=12, day=PAST)
        report = self.data(self.ask_report('600 111 222'))
        phones = {r['id']: r['client_tlf'] for r in report['booking']}
        self.assertEqual(sorted(phones.values()), ['6*****77', '600111222'])

    def test_it_adds_the_other_emails_with_that_phone_and_nothing_else_of_theirs(self):
        self.mine()
        self.theirs()
        archive = self.ask_report('600111222')
        report = self.data(archive)
        self.assertEqual(report[OTHER_KEY], [{'telefono': '34600111222', 'correo': 'o*****a@gmail.com'}])
        whole = self.whole(archive)
        for secret in ('Otra Persona', 'secreto ajeno', OTHER, '2031', 'otra@'):
            self.assertNotIn(secret, whole)
        self.assertIn('o*****a@gmail.com', archive.read('informe.txt').decode())
        self.assertIn(f'{OTHER_KEY}.csv', archive.namelist())

    def test_it_finds_them_through_the_client_record_and_through_the_phone_of_old_bookings(self):
        client_id = self.add_client('34600111222')
        self.mine()
        self.theirs(client_id=client_id)
        self.theirs(email='tercera@yahoo.es')  # sin ficha: se localiza por el teléfono de la propia reserva
        report = self.data(self.ask_report('600111222'))
        self.assertEqual([r['correo'] for r in report[OTHER_KEY]], ['o*****a@gmail.com', 't*****a@yahoo.es'])

    def test_each_other_email_appears_once_whatever_its_number_of_bookings(self):
        self.mine()
        self.theirs()
        self.add_booking(email=OTHER, phone='600111222', hour=15, day=datetime.date(2031, 2, 1))
        self.assertEqual(len(self.data(self.ask_report('600111222'))[OTHER_KEY]), 1)

    def test_the_hidden_part_has_a_fixed_length(self):
        self.mine()
        for email in ('abcdefgh@x.com', 'abcdefghijklmnopqrstuvwxyz@x.com', 'abcd@x.com'):
            self.theirs(email=email)
        masked = [r['correo'] for r in self.data(self.ask_report('600111222'))[OTHER_KEY]]
        self.assertEqual(len(masked), 3)
        self.assertEqual({m.split('@')[0].count('*') for m in masked}, {5})
        self.assertEqual({len(m.split('@')[0]) for m in masked}, {7})

    def test_the_same_email_with_other_case_is_not_listed_as_another(self):
        self.mine()
        self.add_booking(email='MARIA@example.com', phone='600111222', hour=12, day=PAST)
        self.assertNotIn(OTHER_KEY, self.data(self.ask_report('600111222')))

    def test_bookings_of_another_local_are_not_listed(self):
        from models.local import LocalModel
        from models.service import ServiceModel
        from models.work_group import WorkGroupModel
        from models.work_group_worker import WorkGroupWorkerModel
        from models.worker import WorkerModel
        self.mine()
        other = LocalModel(id='d' * 32, name='Otro', tlf='600000001', email='otro@example.com', location='Europe/Madrid', password='x')
        group, worker = WorkGroupModel(name='G', local_id=other.id), WorkerModel(name='Eva')
        db.session.add_all([other, group, worker])
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
        service = ServiceModel(name='Corte', duration=30, price=15.0, work_group_id=group.id)
        db.session.add(service)
        db.session.flush()
        init = datetime.datetime(2031, 6, 21, 10)
        booking = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=30), status_id=self.status_done, client_name='Tercero', client_tlf='600111222',
                               client_email='tercero@example.com', worker_id=worker.id, origin='W')
        db.session.add(booking)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=service.id, booking_id=booking.id))
        db.session.commit()
        self.locals.append(other.id)
        self.assertNotIn(OTHER_KEY, self.data(self.ask_report('600111222')))

    # ---- teléfono que se ignora, sin avisar ----

    def assert_ignored(self, archive):
        report = self.data(archive)
        self.assertNotIn(OTHER_KEY, report)
        for row in report['booking']:
            self.assertNotEqual(row['client_tlf'], '600111222')
        whole = self.whole(archive)
        for secret in ('Otra Persona', OTHER, 'o*****a@gmail.com'):
            self.assertNotIn(secret, whole)

    def test_a_phone_never_used_with_that_email_is_ignored(self):
        """El ataque: escribir con un correo propio el teléfono de otra persona."""
        self.add_booking(phone='699888777', day=PAST)
        self.theirs(phone='600111222')
        self.assert_ignored(self.ask_report('600111222'))

    def test_only_a_past_done_booking_links_the_phone(self):
        self.theirs()
        for status in ('C', 'P', 'X', 'N'):
            with self.subTest(status=status):
                BookingModel.query.filter(BookingModel.client_email == EMAIL).delete()
                db.session.commit()
                self.mine(status=status)
                self.assert_ignored(self.ask_report('600111222'))

    def test_a_done_booking_that_is_not_in_the_past_does_not_link_it(self):
        self.theirs()
        self.mine(day=datetime.date.today() + datetime.timedelta(days=3))
        self.assert_ignored(self.ask_report('600111222'))

    def test_a_booking_of_another_email_does_not_link_it(self):
        self.add_booking(email='alguien@example.com', phone='600111222', day=PAST)
        self.mine(phone='699888777')
        self.theirs()
        self.assert_ignored(self.ask_report('600111222'))

    def test_an_excluded_phone_is_ignored_even_if_it_is_linked(self):
        from models.excluded_phone import ExcludedPhoneModel
        self.mine()
        self.theirs()
        db.session.add(ExcludedPhoneModel(local_id=self.local_id, phone_norm='34600111222', reason='salón', datetime_created=datetime.datetime(2030, 1, 1)))
        db.session.commit()
        self.assert_ignored(self.ask_report('600111222'))

    def test_an_unusable_phone_is_a_validation_error_and_sends_nothing(self):
        self.mine()
        for phone in ('12', 'abc', '912345678', '+0 123'):
            with self.subTest(phone=phone):
                self.assertEqual(self.ask(EMAIL, phone=phone).status_code, 422)
        self.assertEqual(self.sent.call_count, 0)

    # ---- no revela nada ----

    def test_the_answer_is_the_same_whatever_the_phone(self):
        self.mine()
        self.theirs()
        answers = []
        for extra in ({}, {'phone': '600111222'}, {'phone': '699000000'}):
            self.sent.reset_mock()
            r = self.ask(EMAIL, **extra)
            answers.append((r.status_code, r.json, self.sent.call_count))
            PrivacyRequestModel.query.delete()  # sin el enfriamiento de 10 minutos entre enlaces del mismo correo
            db.session.commit()
        self.assertEqual(len(set(map(str, answers))), 1)

    def test_the_email_with_the_link_does_not_mention_the_phone(self):
        self.mine()
        self.ask(EMAIL, phone='600111222')
        self.assertNotIn('600111222', self.sent.call_args[0][3])
        self.assertNotIn('600111222', self.sent.call_args[0][2])

    def test_the_phone_is_kept_only_encrypted_and_only_while_the_link_lives(self):
        self.mine()
        self.ask(EMAIL, phone='600111222')
        row = PrivacyRequestModel.query.one()
        self.assertTrue(row.phone_enc)
        self.assertNotIn('600111222', row.phone_enc + row.identifier_hmac + (row.identifier_enc or ''))
        self.assertTrue(self.confirm(self.last_token()).status_code == 200)
        db.session.expire_all()
        self.assertIsNone(PrivacyRequestModel.query.one().phone_enc)

    def test_a_phone_that_does_not_pass_is_not_even_stored(self):
        self.mine(phone='699888777')
        self.ask(EMAIL, phone='600111222')
        self.assertIsNone(PrivacyRequestModel.query.one().phone_enc)

    def test_a_link_without_a_phone_has_no_phone_column(self):
        self.mine()
        self.ask(EMAIL)
        self.assertIsNone(PrivacyRequestModel.query.one().phone_enc)

    # ---- se vuelve a comprobar al descargar, y un fallo no pierde el teléfono ----

    def test_the_link_is_checked_again_when_the_report_is_made(self):
        self.mine()
        self.theirs()
        self.ask(EMAIL, phone='600111222')
        token = self.last_token()
        BookingModel.query.filter(BookingModel.client_email == EMAIL).update({'status_id': StatusModel.query.filter_by(status='X').first().id})
        db.session.commit()
        self.assert_ignored(self.open_zip(self.confirm(token)))

    def test_a_failed_download_gives_the_link_back_with_its_phone(self):
        self.mine()
        self.theirs()
        self.ask(EMAIL, phone='600111222')
        token = self.last_token()
        with mock.patch('resources.privacy.report_zip', side_effect=RuntimeError('boom')):
            self.assertEqual(self.confirm(token).status_code, 500)
        self.assertTrue(PrivacyRequestModel.query.one().phone_enc)
        self.assertIn(OTHER_KEY, self.data(self.open_zip(self.confirm(token))))

    # ---- el informe dice lo que hace ----

    def test_the_text_explains_the_hidden_phones(self):
        self.mine()
        without = self.ask_report().read('informe.txt').decode()
        self.assertIn('ocultas', without)
        self.assertIn('indicando ese teléfono', without)
        with_phone = self.ask_report('600111222').read('informe.txt').decode()
        self.assertIn('salvo el que indicaste', with_phone)

    def test_the_administrator_report_is_not_masked(self):
        self.mine()
        r = self.client.post(getUrl('admin', 'privacy', 'client', 'report'), headers={'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'},
                             data=json.dumps({'local_id': self.local_id, 'email': EMAIL}), content_type='application/json')
        archive = self.open_zip(r)
        self.assertEqual(self.data(archive)['booking'][0]['client_tlf'], '600111222')
        self.assertNotIn(OTHER_KEY, self.data(archive))


class TestAdminReport(PrivacyCase):

    def admin(self, body, token=None):
        headers = {'Authorization': f'Bearer {token or config_test.ADMIN_TOKEN}'} if token != '' else {}
        return self.client.post(getUrl('admin', 'privacy', 'client', 'report'), headers=headers, data=json.dumps(body), content_type='application/json')

    def test_it_needs_an_admin_token(self):
        self.add_booking()
        body = {'local_id': self.local_id, 'email': EMAIL}
        self.assertEqual(self.admin(body, token='').status_code, 401)
        self.assertEqual(self.admin(body, token=self.a.refresh_token).status_code, 403)  # el token de un local no vale
        self.assertEqual(self.admin(body, token='basura').status_code, 401)

    def test_by_email_and_by_phone(self):
        client_id = self.add_client()
        booking = self.add_booking(client_id=client_id)
        by_email = self.report(self.admin({'local_id': self.local_id, 'email': EMAIL}))
        by_phone = self.report(self.admin({'local_id': self.local_id, 'phone': '600111222'}))
        self.assertEqual([r['id'] for r in by_email['booking']], [booking])
        self.assertEqual([r['id'] for r in by_phone['booking']], [booking])

    def test_it_leaves_a_record_without_the_identifier(self):
        self.add_booking()
        self.admin({'local_id': self.local_id, 'email': EMAIL})
        row = PrivacyRequestModel.query.first()
        self.assertEqual((row.kind, row.channel, row.status), ('access', 'admin', 'completed'))
        self.assertIsNotNone(row.admin_token_id)
        self.assertNotIn('maria', json.dumps({c.name: str(getattr(row, c.name)) for c in row.__table__.columns}).lower())

    def test_without_data_it_is_404_and_recorded(self):
        r = self.admin({'local_id': self.local_id, 'email': 'nadie@example.com'})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(PrivacyRequestModel.query.first().status, 'no_data')

    def test_validation(self):
        for body in ({'local_id': self.local_id}, {'local_id': self.local_id, 'email': EMAIL, 'phone': '600111222'}, {'local_id': self.local_id, 'phone': '12'}):
            with self.subTest(body=body):
                self.assertEqual(self.admin(body).status_code, 422)
        self.assertEqual(self.admin({'local_id': 'nope', 'email': EMAIL}).status_code, 404)

    def test_it_works_even_with_the_public_flow_off(self):
        self.add_booking()
        with mock.patch.object(g, 'PRIVACY_PUBLIC_ENABLED', False):
            self.assertEqual(self.admin({'local_id': self.local_id, 'email': EMAIL}).status_code, 200)
