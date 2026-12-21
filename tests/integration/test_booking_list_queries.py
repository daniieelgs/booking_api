"""Rendimiento del listado del backoffice (`GET /booking/all`): el número de consultas a la BD no debe crecer con el número de reservas.

Antes cargaba los servicios y las líneas de servicio de cada reserva con una consulta propia (N+1): un mes con ~500 reservas hacía
~950 consultas y tardaba ~9 s en producción.
"""
import datetime

from sqlalchemy import event

from app import db
from models.booking import BookingModel
from models.service import ServiceModel
from models.work_group import WorkGroupModel
from tests.integration.test_absent import A, AbsentCase, at

LIST_URL = '/api/v1/booking/all'


class TestBookingListQueries(AbsentCase):

    def setUp(self):
        super().setUp()
        group = WorkGroupModel.query.filter_by(local_id=A).first()
        self.services = []
        for name, price in (('Corte', 15.0), ('Barba', 8.5), ('Tinte', 30.0)):
            service = ServiceModel(name=name, duration=30, price=price, work_group_id=group.id)
            db.session.add(service)
            self.services.append(service)
        db.session.commit()

    def add(self, count):
        for i in range(count):
            day = at(1, hour=9) + datetime.timedelta(minutes=30 * i)
            booking_id = self.booking('C', day, worker=self.eva if i % 2 else self.luis)
            booking = db.session.get(BookingModel, booking_id)
            booking.services = [self.services[i % 3], self.services[(i + 1) % 3]]
        db.session.commit()
        db.session.expire_all()

    def queries(self):
        counter = []

        def count(conn, cursor, statement, *args):
            counter.append(statement)

        event.listen(db.engine, 'before_cursor_execute', count)
        try:
            day = at(1).strftime('%Y-%m-%d')
            response = self.client.get(f'{LIST_URL}?date={day}', headers=self.owner())
        finally:
            event.remove(db.engine, 'before_cursor_execute', count)
        self.assertEqual(response.status_code, 200, response.json)
        return len(counter), response.json['bookings']

    def test_the_number_of_queries_does_not_grow_with_the_number_of_bookings(self):
        self.add(4)
        few, bookings = self.queries()
        self.assertEqual(len(bookings), 4)
        self.add(26)
        many, bookings = self.queries()
        self.assertEqual(len(bookings), 30)
        self.assertEqual(many, few, f'{few} consultas con 4 reservas y {many} con 30: hay una consulta por reserva')

    def test_the_total_price_and_the_services_are_still_right(self):
        self.add(3)
        _, bookings = self.queries()
        for booking in bookings:
            self.assertEqual(len(booking['services']), 2)
            self.assertAlmostEqual(booking['total_price'], sum(s['price'] for s in booking['services']))
