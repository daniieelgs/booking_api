"""Quién crea cada reserva (#248): `booking.origin` (`W` web, `S` peluquero, `O` dueña, `A` administrador) y, para `S`, el peluquero (`booking_staff_creation`).

El origen lo fija el servidor según la sesión; nunca viene del cuerpo. Modificar la reserva no lo cambia. La dueña ve el peluquero creador (`created_by`) y el
peluquero no; el cliente no ve nada de esto.
"""
import datetime
import json

from flask_testing import TestCase

from app import create_app, db
from globals import USER_ROLE, WORKER_ROLE
from helpers.security import generateTokens
from models.booking import BookingModel
from models.booking_staff_creation import BookingStaffCreationModel
from models.user_session import UserSessionModel
from tests.config_test import config_test, getUrl
from tests.configure_local_base import configure


class OriginCase(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.a = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1)
        self.locals = list(self.a.locals)
        self.local_id = self.a.local['id']
        self.service = self.a.services[0]['id']
        self.worker_ids = [w['id'] for w in self.a.workers]

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    # ---- ayudas ----

    def owner(self):
        return {'Authorization': f"Bearer {self.a.refresh_token}"}

    def worker(self, worker_id, role=WORKER_ROLE):
        if not UserSessionModel.query.filter_by(user=role).first():
            db.session.add(UserSessionModel(user=role, name='Worker'))
            db.session.commit()
        token = generateTokens(self.local_id, self.local_id, access_token=False, refresh_token=True, claims={}, user_role=role, user_id=worker_id)
        return {'Authorization': f'Bearer {token}'}

    def body(self, days=1, hour=10, **extra):
        day = (datetime.datetime.now() + datetime.timedelta(days=days)).strftime('%Y-%m-%d')
        return {'client_name': 'Client Test', 'client_tlf': '123456789', 'client_email': 'client@example.com',
                'datetime_init': f'{day} {hour:02d}:00:00', 'services_ids': [self.service], **extra}

    def create(self, headers=None, **kw):
        extra = kw.pop('extra', {})
        url = getUrl('booking') if headers is not None else getUrl('booking', 'local', self.local_id)
        return self.client.post(url, headers=headers or {}, data=json.dumps(self.body(**kw, **extra)), content_type='application/json')

    def detail(self, booking_id, headers=None):
        return self.client.get(getUrl('booking', booking_id), headers=headers or self.owner())


class TestOriginByCreator(OriginCase):

    def test_a_public_booking_is_web_and_has_no_creator(self):
        r = self.create()
        self.assertEqual(r.status_code, 201, r.json)
        seen = self.detail(r.json['booking']['id']).json
        self.assertEqual(seen['origin'], 'W')
        self.assertIsNone(seen['created_by'])

    def test_the_public_body_cannot_set_the_origin(self):
        for field, value in (('origin', 'O'), ('origin', 'S'), ('created_by', {'id': 1}), ('origin_id', 2)):
            with self.subTest(field=field):
                r = self.create(extra={field: value})
                self.assertEqual(r.status_code, 422, r.json)
        self.assertEqual(BookingModel.query.count(), 0)

    def test_a_booking_created_by_the_owner_is_owner_origin(self):
        r = self.create(self.owner())
        self.assertEqual(r.status_code, 201, r.json)
        seen = self.detail(r.json['id']).json
        self.assertEqual((seen['origin'], seen['created_by']), ('O', None))
        self.assertIsNone(db.session.get(BookingStaffCreationModel, r.json['id']))

    def test_a_booking_created_by_a_worker_stores_which_worker(self):
        creator = self.worker_ids[1]
        r = self.create(self.worker(creator))
        self.assertEqual(r.status_code, 201, r.json)
        seen = self.detail(r.json['id']).json
        self.assertEqual(seen['origin'], 'S')
        self.assertEqual(seen['created_by']['id'], creator)
        self.assertEqual(db.session.get(BookingStaffCreationModel, r.json['id']).worker_id, creator)

    def test_a_worker_can_book_for_another_worker_and_is_still_the_creator(self):
        creator, other = self.worker_ids[0], self.worker_ids[1]
        r = self.create(self.worker(creator), extra={'worker_id': other})
        self.assertEqual(r.status_code, 201, r.json)
        booking = db.session.get(BookingModel, r.json['id'])
        self.assertEqual((booking.worker_id, booking.origin, booking.staff_creation.worker_id), (other, 'S', creator))

    def test_a_worker_cannot_force_over_a_busy_slot(self):
        creator, other = self.worker_ids[0], self.worker_ids[1]
        self.assertEqual(self.create(self.owner(), extra={'worker_id': other}).status_code, 201)
        r = self.client.post(getUrl('booking') + '?force=true', headers=self.worker(creator), data=json.dumps(self.body(worker_id=other)),
                             content_type='application/json')
        self.assertEqual(r.status_code, 409, r.json)
        self.assertEqual(BookingModel.query.count(), 1)

    def test_the_body_of_an_authenticated_create_cannot_set_it_either(self):
        for headers in (self.owner(), self.worker(self.worker_ids[0])):
            r = self.create(headers, extra={'origin': 'W'})
            self.assertEqual(r.status_code, 422, r.json)
        self.assertEqual(BookingModel.query.count(), 0)

    def test_a_customer_session_cannot_create_through_the_backoffice_endpoint(self):
        booking = self.create().json['booking']['id']
        r = self.create(self.worker(booking, role=USER_ROLE), days=2)
        self.assertEqual(r.status_code, 403, r.json)
        self.assertEqual(BookingModel.query.count(), 1)

    def test_the_admin_endpoint_marks_the_administrator(self):
        body = self.body(worker_id=self.worker_ids[0])
        r = self.client.post(getUrl('booking', 'admin'), headers={'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'}, data=json.dumps(body),
                             content_type='application/json')
        self.assertEqual(r.status_code, 201, r.json)
        self.assertEqual(db.session.get(BookingModel, r.json['booking']['id']).origin, 'A')


class TestModificationsKeepTheOrigin(OriginCase):

    def test_updating_a_booking_never_changes_who_created_it(self):
        creator = self.worker_ids[0]
        booking_id = self.create(self.worker(creator)).json['id']
        patch = self.client.patch(getUrl('booking', booking_id), headers=self.owner(), data=json.dumps({'client_name': 'Otro Nombre'}),
                                  content_type='application/json')
        self.assertEqual(patch.status_code, 200, patch.json)
        put = self.client.put(getUrl('booking', booking_id), headers=self.owner(), content_type='application/json',
                              data=json.dumps({**self.body(days=2), 'worker_id': creator, 'new_status': 'C'}))
        self.assertEqual(put.status_code, 200, put.json)
        db.session.expire_all()
        booking = db.session.get(BookingModel, booking_id)
        self.assertEqual((booking.origin, booking.staff_creation.worker_id), ('S', creator))

    def test_a_public_booking_stays_web_when_the_staff_edits_it(self):
        booking_id = self.create().json['booking']['id']
        self.client.patch(getUrl('booking', booking_id), headers=self.owner(), data=json.dumps({'client_name': 'Otro Nombre'}), content_type='application/json')
        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, booking_id).origin, 'W')

    def test_the_staff_cannot_change_the_origin_by_sending_it_when_updating(self):
        booking_id = self.create().json['booking']['id']
        for method in ('patch', 'put'):
            body = {'origin': 'O', 'created_by': {'id': self.worker_ids[0]}}
            if method == 'put':
                body = {**self.body(days=2), 'worker_id': self.worker_ids[0], 'new_status': 'C', **body}
            r = getattr(self.client, method)(getUrl('booking', booking_id), headers=self.owner(), data=json.dumps(body), content_type='application/json')
            self.assertEqual(r.status_code, 200, r.json)  # lo que devuelve el GET se puede reenviar: se ignora
            db.session.expire_all()
            self.assertEqual(db.session.get(BookingModel, booking_id).origin, 'W')
            self.assertIsNone(db.session.get(BookingModel, booking_id).staff_creation)


class TestWhoSeesWhat(OriginCase):

    def setUp(self):
        super().setUp()
        self.creator = self.worker_ids[0]
        self.booking_id = self.create(self.worker(self.creator), extra={'worker_id': self.creator}).json['id']  # sin worker_id podría tocarle a otro

    def test_the_owner_sees_the_creator_in_the_detail_and_in_the_listing(self):
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        listing = self.client.get(getUrl('booking', 'all') + f'?date={day}', headers=self.owner())
        self.assertEqual(listing.status_code, 200, listing.json)
        item = [b for b in listing.json['bookings'] if b['id'] == self.booking_id][0]
        self.assertEqual((item['origin'], item['created_by']['id']), ('S', self.creator))

    def test_a_worker_sees_the_origin_but_never_who_created_it(self):
        seen = self.detail(self.booking_id, self.worker(self.creator))
        self.assertEqual(seen.status_code, 200, seen.json)
        self.assertEqual(seen.json['origin'], 'S')
        self.assertNotIn('created_by', seen.json)
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        listing = self.client.get(getUrl('booking', 'all') + f'?date={day}', headers=self.worker(self.creator))
        self.assertEqual(listing.status_code, 200, listing.json)
        item = [b for b in listing.json['bookings'] if b['id'] == self.booking_id][0]
        self.assertEqual(item['origin'], 'S')
        self.assertNotIn('created_by', item)

    def test_the_owner_then_the_worker_in_the_same_context_never_share_the_answer(self):
        """`flask_testing` mantiene un contexto de petición abierto: la caché del rol no puede arrastrarse de una identidad a otra."""
        self.assertIn('created_by', self.detail(self.booking_id).json)
        self.assertNotIn('created_by', self.detail(self.booking_id, self.worker(self.creator)).json)
        self.assertIn('created_by', self.detail(self.booking_id).json)

    def test_the_customer_and_the_public_never_see_it(self):
        created = self.create(days=3)
        self.assertEqual(created.status_code, 201, created.json)
        self.assertNotIn('origin', created.json['booking'])
        self.assertNotIn('created_by', created.json['booking'])
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        public = self.client.get(getUrl('booking', 'local', self.local_id) + f'?date={day}')
        self.assertNotIn('origin', json.dumps(public.json))
        self.assertNotIn('created_by', json.dumps(public.json))
        session = self.client.get(getUrl('booking') + f"?session={created.json['session_token']}", headers={'Authorization': f"Bearer {created.json['session_token']}"})
        self.assertEqual(session.status_code, 200, session.json)
        self.assertNotIn('origin', session.json)
        self.assertNotIn('created_by', session.json)

    def test_another_local_sees_nothing(self):
        data = {'name': 'Other-Local', 'tlf': '987654321', 'email': 'other@test.com', 'address': 'Other Address', 'postal_code': '11111',
                'village': 'Other Village', 'province': 'Other Province', 'location': 'Europe/Madrid'}
        other = self.client.post(getUrl('local'), data=json.dumps(data), headers={'Authorization': f'Bearer {config_test.ADMIN_TOKEN}'},
                                 content_type='application/json')
        self.assertEqual(other.status_code, 201, other.json)
        self.locals.append(other.json['local']['id'])
        r = self.detail(self.booking_id, {'Authorization': f"Bearer {other.json['refresh_token']}"})
        self.assertEqual(r.status_code, 403, r.json)
        self.assertNotIn('created_by', json.dumps(r.json))


class TestErasure(OriginCase):

    def test_deleting_the_booking_deletes_its_creator_row(self):
        booking_id = self.create(self.worker(self.worker_ids[0])).json['id']
        db.session.execute(db.text('PRAGMA foreign_keys = ON'))  # SQLite no aplica las FK por defecto; MariaDB sí
        db.session.execute(db.text('DELETE FROM service_booking'))  # única hija de `booking` sin ON DELETE CASCADE hasta #220
        db.session.query(BookingModel).filter_by(id=booking_id).delete()
        db.session.commit()
        self.assertEqual(BookingStaffCreationModel.query.count(), 0)
