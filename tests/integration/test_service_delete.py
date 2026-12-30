"""Borrar un servicio que ya usaron reservas terminadas: se borra y las reservas siguen existiendo sin él."""
import json
from datetime import datetime, timedelta

from flask_testing import TestCase

from app import create_app, db
from models.booking import BookingModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from models.work_group import WorkGroupModel
from models.worker import WorkerModel
from tests.config_test import config_test, getUrl


class TestDeleteServiceWithPastBookings(TestCase):
    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        db.create_all()
        config_test.config(db=db)

        res = self.client.post(getUrl("local"), data=json.dumps({"name": "Local-Service-Delete", "tlf": "123456789",
                                                                 "email": "service.delete@test.com", "location": "Europe/Madrid"}),
                               headers={"Authorization": f"Bearer {config_test.ADMIN_TOKEN}"}, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.locals.append(res.json["local"]["id"])
        self.auth = {"Authorization": f"Bearer {res.json['refresh_token']}"}
        self.fresh_auth = {"Authorization": f"Bearer {res.json['access_token']}"}

        group = self.client.post(getUrl("work_group"), headers=self.auth, data=json.dumps({"name": "Grupo", "description": "g"}),
                                 content_type="application/json")
        self.assertEqual(group.status_code, 201)

        self.service_ids = []
        for name in ("Corte", "Tinte"):
            res = self.client.post(getUrl("service"), headers=self.auth, content_type="application/json",
                                   data=json.dumps({"name": name, "duration": 30, "price": 15.0, "work_group": group.json["id"]}))
            self.assertEqual(res.status_code, 201)
            self.service_ids.append(res.json["id"])

        worker = WorkerModel(name="Barbero", last_name="Test")
        worker.work_groups.append(WorkGroupModel.query.get(group.json["id"]))
        db.session.add(worker)
        db.session.commit()
        self.worker_id = worker.id
        self.booking_id = self._booking(self.service_ids, days=-5, status="D")

    def _booking(self, service_ids, days, status="C"):
        init = datetime.now() + timedelta(days=days)
        booking = BookingModel(datetime_init=init, datetime_end=init + timedelta(minutes=30 * len(service_ids)), client_name="Cliente Historico",
                               client_tlf="600123123", client_email="hist@test.com",
                               status_id=StatusModel.query.filter_by(status=status).first().id, worker_id=self.worker_id,
                               services=[ServiceModel.query.get(i) for i in service_ids])
        db.session.add(booking)
        db.session.commit()
        return booking.id

    def _remove_worker_from_past_booking(self):
        BookingModel.query.get(self.booking_id).worker_id = None
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def test_delete_one_service(self):
        deleted, kept = self.service_ids

        res = self.client.delete(getUrl("service", deleted), headers=self.fresh_auth)

        self.assertEqual(res.status_code, 204, res.data)
        db.session.expire_all()
        self.assertIsNone(ServiceModel.query.get(deleted))
        self.assertEqual([s.id for s in BookingModel.query.get(self.booking_id).services], [kept])
        self.assertEqual(ServiceBookingModel.query.filter_by(service_id=deleted).count(), 0)

    def test_delete_all_services(self):
        res = self.client.delete(getUrl("service"), headers=self.fresh_auth)

        self.assertEqual(res.status_code, 204, res.data)
        db.session.expire_all()
        self.assertEqual(ServiceModel.query.count(), 0)
        self.assertEqual(ServiceBookingModel.query.count(), 0)
        self.assertIsNotNone(BookingModel.query.get(self.booking_id))

    def test_delete_all_services_is_refused_with_pending_bookings(self):
        booking_id = self._booking(self.service_ids, days=3)

        res = self.client.delete(getUrl("service"), headers=self.fresh_auth)

        self.assertEqual(res.status_code, 409)
        db.session.expire_all()
        self.assertEqual(ServiceModel.query.count(), 2)
        self.assertEqual(len(BookingModel.query.get(booking_id).services), 2)

    def test_delete_is_refused_if_a_booking_without_worker_would_lose_its_local(self):
        first, second = self.service_ids
        self._remove_worker_from_past_booking()

        self.assertEqual(self.client.delete(getUrl("service"), headers=self.fresh_auth).status_code, 409)
        self.assertEqual(self.client.delete(getUrl("service", first), headers=self.fresh_auth).status_code, 204)  # le queda otro servicio
        self.assertEqual(self.client.delete(getUrl("service", second), headers=self.fresh_auth).status_code, 409)
        self.assertEqual(self.client.delete(getUrl("service", second) + "?force=true", headers=self.fresh_auth).status_code, 409)
        db.session.expire_all()
        self.assertEqual([s.id for s in BookingModel.query.get(self.booking_id).services], [second])
