"""Precio por reserva (#340): cambiar el precio de un servicio no cambia el de las reservas ya creadas, en ninguna de las respuestas de la API."""
import datetime
import json

from flask_testing import TestCase

import globals as g
from app import create_app, db
from helpers.security import generateTokens
from models.booking import BookingModel
from models.service_booking import ServiceBookingModel
from models.user_session import UserSessionModel
from tests.config_test import config_test, getUrl, setParams
from tests.configure_local_base import configure


class TestBookingPrices(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        config_test.config(db=db)
        if not UserSessionModel.query.filter_by(user=g.WORKER_ROLE).first():
            db.session.add(UserSessionModel(user=g.WORKER_ROLE, name='Worker'))
            db.session.commit()
        self.local = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, set_smtp_settings=False, set_local_settings=False)
        self.addCleanup(self.cleanup)
        # Primer grupo: servicios de 10, 20 y 30; los peluqueros 1 y 3 solo son de ese grupo
        self.cheap, self.medium = self.local.work_groups[0]['services'][:2]
        self.worker, self.other_worker = self.local.workers[0]['id'], self.local.workers[2]['id']
        self.day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')

    def cleanup(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.local.locals)

    # ---- ayudas ----

    def owner(self):
        return {'Authorization': f'Bearer {self.local.refresh_token}'}

    def send(self, method, url, body=None, headers=None):
        return getattr(self.client, method)(url, data=None if body is None else json.dumps(body), headers=headers or {}, content_type='application/json')

    def book(self, services=None, hour='10:00:00', tlf='600123456'):
        body = {'client_name': 'Client Test', 'client_tlf': tlf, 'client_email': 'client@example.com', 'datetime_init': f'{self.day} {hour}',
                'services_ids': [s['id'] for s in services or [self.cheap]], 'worker_id': self.worker}
        r = self.send('post', getUrl('booking', 'local', self.local.local['id']), body)
        self.assertEqual(r.status_code, 201, r.json)
        return r.json

    def set_price(self, service, price, duration=None):
        body = {'name': service['name'], 'duration': duration or service['duration'], 'price': price, 'work_group': service['work_group']}
        r = self.send('put', getUrl('service', service['id']), body, self.owner())
        self.assertEqual(r.status_code, 200, r.json)

    def owner_view(self, booking_id):
        r = self.send('get', getUrl('booking', booking_id), headers=self.owner())
        self.assertEqual(r.status_code, 200, r.json)
        return r.json

    def patch(self, booking_id, body):
        r = self.send('patch', getUrl('booking', booking_id), body, self.owner())
        self.assertEqual(r.status_code, 200, r.json)
        return r.json

    def assertPrices(self, booking, expected):
        """`expected`: `{servicio: precio}`; comprueba `services[].price` y `total_price`."""
        self.assertEqual({s['id']: s['price'] for s in booking['services']}, {s['id']: price for s, price in expected})
        self.assertEqual(booking['total_price'], sum(price for _, price in expected))

    # ---- precio congelado ----

    def test_raising_the_price_keeps_the_price_of_the_existing_booking(self):
        old = self.book()['booking']
        self.set_price(self.cheap, 15)
        new = self.book(hour='12:00:00')['booking']

        self.assertPrices(self.owner_view(old['id']), [(self.cheap, 10)])
        self.assertPrices(new, [(self.cheap, 15)])
        self.assertPrices(self.owner_view(new['id']), [(self.cheap, 15)])

    def test_lowering_the_price_keeps_the_price_of_the_existing_booking(self):
        old = self.book()['booking']
        self.set_price(self.cheap, 5)
        self.assertPrices(self.owner_view(old['id']), [(self.cheap, 10)])

    def test_the_line_stores_the_price_at_booking_time(self):
        booking_id = self.book([self.cheap, self.medium])['booking']['id']
        lines = ServiceBookingModel.query.filter_by(booking_id=booking_id).all()
        self.assertEqual({line.service_id: line.price for line in lines}, {self.cheap['id']: 10, self.medium['id']: 20})

    def test_every_view_of_the_booking_shows_the_booked_price(self):
        created = self.book()
        booking_id = created['booking']['id']
        self.set_price(self.cheap, 15)
        expected = [(self.cheap, 10)]

        self.assertPrices(self.owner_view(booking_id), expected)

        client = self.send('get', setParams(getUrl('booking'), session=created['session_token']))
        self.assertEqual(client.status_code, 200, client.json)
        self.assertPrices(client.json, expected)

        listed = self.send('get', setParams(getUrl('booking', 'all'), date=self.day), headers=self.owner())
        self.assertEqual(listed.status_code, 200, listed.json)
        self.assertPrices(listed.json['bookings'][0], expected)

        token = generateTokens(self.local.local['id'], self.local.local['id'], user_role=g.WORKER_ROLE, user_id=self.worker)
        as_worker = self.send('get', setParams(getUrl('booking', 'all'), date=self.day), headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(as_worker.status_code, 200, as_worker.json)
        self.assertPrices(as_worker.json['bookings'][0], expected)

        db.session.expire_all()
        client_id = db.session.get(BookingModel, booking_id).client_id
        history = self.send('get', getUrl('client', client_id), headers=self.owner())
        self.assertEqual(history.status_code, 200, history.json)
        self.assertPrices(history.json['bookings'][0], expected)

        # el email toma el total de aquí
        db.session.expire_all()
        self.assertEqual(db.session.get(BookingModel, booking_id).total_price, 10)

    def test_a_line_without_stored_price_uses_the_current_one(self):
        booking_id = self.book()['booking']['id']
        ServiceBookingModel.query.filter_by(booking_id=booking_id).update({'price': None})
        db.session.commit()
        self.set_price(self.cheap, 15)
        self.assertPrices(self.owner_view(booking_id), [(self.cheap, 15)])

    # ---- modificar la reserva ----

    def test_changing_the_time_and_the_worker_keeps_the_price(self):
        booking_id = self.book()['booking']['id']
        self.set_price(self.cheap, 15)

        moved = self.patch(booking_id, {'datetime_init': f'{self.day} 17:00:00', 'worker_id': self.other_worker})

        self.assertPrices(moved, [(self.cheap, 10)])
        self.assertPrices(self.owner_view(booking_id), [(self.cheap, 10)])

    def test_an_added_service_enters_at_the_current_price(self):
        booking_id = self.book()['booking']['id']
        self.set_price(self.cheap, 15)
        self.set_price(self.medium, 25)

        changed = self.patch(booking_id, {'services_ids': [self.cheap['id'], self.medium['id']]})

        self.assertPrices(changed, [(self.cheap, 10), (self.medium, 25)])
        self.assertPrices(self.owner_view(booking_id), [(self.cheap, 10), (self.medium, 25)])

    def test_a_replaced_service_enters_at_the_current_price(self):
        booking_id = self.book([self.cheap, self.medium])['booking']['id']
        self.set_price(self.medium, 25)

        self.assertPrices(self.patch(booking_id, {'services_ids': [self.cheap['id']]}), [(self.cheap, 10)])
        self.assertPrices(self.patch(booking_id, {'services_ids': [self.medium['id']]}), [(self.medium, 25)])

    def test_the_client_changing_the_time_keeps_the_price(self):
        created = self.book()
        self.set_price(self.cheap, 15)

        r = self.send('patch', setParams(getUrl('booking'), session=created['session_token']), {'datetime_init': f'{self.day} 17:00:00'})

        self.assertEqual(r.status_code, 200, r.json)
        self.assertPrices(self.owner_view(created['booking']['id']), [(self.cheap, 10)])

    def test_changing_the_duration_of_the_service_recalculates_the_end_and_keeps_the_price(self):
        booking_id = self.book()['booking']['id']

        self.set_price(self.cheap, 15, duration=45)

        booking = self.owner_view(booking_id)
        self.assertEqual(booking['datetime_end'][11:], '10:45:00')
        self.assertPrices(booking, [(self.cheap, 10)])

    def test_deleting_a_booking_after_listing_it_removes_its_lines(self):
        booking_id = self.book()['booking']['id']
        self.send('get', setParams(getUrl('booking', 'all'), date=self.day), headers=self.owner())

        r = self.send('delete', getUrl('booking', booking_id), headers=self.owner())

        self.assertEqual(r.status_code, 204, r.data)
        self.assertEqual(ServiceBookingModel.query.filter_by(booking_id=booking_id).count(), 0)
