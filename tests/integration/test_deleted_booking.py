"""Una reserva que ya no existe (borrada a los 18 meses, #220) no debe romper la API: cada endpoint por id responde 404, nunca 500."""
import datetime
import json

from flask_testing import TestCase

from app import create_app, db
from models.booking import BookingModel
from models.service_booking import ServiceBookingModel
from tests.config_test import config_test, getUrl
from tests.configure_local_base import configure


class TestDeletedBooking(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.a = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1)
        self.locals = list(self.a.locals)
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        body = {'client_name': 'Client Test', 'client_tlf': '123456789', 'client_email': 'client@example.com', 'datetime_init': f'{day} 10:00:00',
                'services_ids': [self.a.services[0]['id']]}
        created = self.client.post(getUrl('booking', 'local', self.a.local['id']), data=json.dumps(body), content_type='application/json')
        self.assertEqual(created.status_code, 201, created.json)
        self.booking_id = created.json['booking']['id']
        self.customer = {'Authorization': f"Bearer {created.json['session_token']}"}
        ServiceBookingModel.query.filter_by(booking_id=self.booking_id).delete()
        BookingModel.query.filter_by(id=self.booking_id).delete()
        db.session.commit()
        self.owner = {'Authorization': f'Bearer {self.a.refresh_token}'}

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def call(self, method, *path, headers=None, body=None):
        return getattr(self.client, method)(getUrl('booking', *path), headers=headers or self.owner, data=json.dumps(body or {}), content_type='application/json')

    def test_the_endpoints_by_id_answer_404(self):
        for method, path in (('get', (self.booking_id,)), ('delete', ('cancel', self.booking_id)), ('get', ('confirm', self.booking_id)),
                             ('put', ('absent', self.booking_id)), ('delete', ('absent', self.booking_id)), ('delete', (self.booking_id,))):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.call(method, *path).status_code, 404)

    def test_the_old_customer_link_does_not_crash(self):
        r = self.client.get(getUrl('booking') + f"?session={self.customer['Authorization'].split(' ')[1]}", headers=self.customer)
        self.assertIn(r.status_code, (401, 404), r.json)
