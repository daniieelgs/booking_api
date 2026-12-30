"""Desactivación de servicios: un servicio inactivo no se ofrece ni se puede reservar, pero las reservas que ya lo tienen siguen igual."""
import json
from datetime import datetime, timedelta

from flask_testing import TestCase

from app import create_app, db
from models.booking import BookingModel
from models.service import ServiceModel
from models.status import StatusModel
from models.timetable import TimetableModel
from models.weekday import WeekdayModel
from models.work_group import WorkGroupModel
from models.worker import WorkerModel
from tests.config_test import config_test, getUrl, setParams


class TestServiceActive(TestCase):
    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        db.create_all()
        config_test.config(db=db)

        res = self.client.post(getUrl("local"), data=json.dumps({"name": "Local-Service-Active", "tlf": "123456789",
                                                                 "email": "service.active@test.com", "location": "Europe/Madrid"}),
                               headers={"Authorization": f"Bearer {config_test.ADMIN_TOKEN}"}, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.local_id = res.json["local"]["id"]
        self.refresh_token = res.json["refresh_token"]
        self.locals.append(self.local_id)
        self.auth = {"Authorization": f"Bearer {self.refresh_token}"}
        self.fresh_auth = {"Authorization": f"Bearer {res.json['access_token']}"}  # el borrado exige un token de acceso

        group = self.client.post(getUrl("work_group"), headers=self.auth, data=json.dumps({"name": "Grupo", "description": "g"}),
                                 content_type="application/json")
        self.assertEqual(group.status_code, 201)
        self.group_id = group.json["id"]

        for weekday in WeekdayModel.query.all():
            db.session.add(TimetableModel(local_id=self.local_id, weekday_id=weekday.id,
                                          opening_time=datetime.strptime("09:00", "%H:%M").time(),
                                          closing_time=datetime.strptime("21:00", "%H:%M").time()))
        worker = WorkerModel(name="Barbero", last_name="Test")
        worker.work_groups.append(WorkGroupModel.query.get(self.group_id))
        db.session.add(worker)
        db.session.commit()
        self.worker_id = worker.id

        self.kept_id = self._create_service("Corte")
        self.retired_id = self._create_service("Permanente")

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def _service_body(self, name, **extra):
        return {"name": name, "duration": 30, "price": 15.0, "work_group": self.group_id, **extra}

    def _create_service(self, name):
        res = self.client.post(getUrl("service"), headers=self.auth, data=json.dumps(self._service_body(name)), content_type="application/json")
        self.assertEqual(res.status_code, 201, res.json)
        self.assertTrue(res.json["active"])
        return res.json["id"]

    def _set_active(self, service_id, active, name="Permanente", headers=None):
        return self.client.put(getUrl("service", service_id), headers=headers or self.auth,
                               data=json.dumps(self._service_body(name, active=active)), content_type="application/json")

    def _deactivate(self):
        res = self._set_active(self.retired_id, False)
        self.assertEqual(res.status_code, 200, res.json)
        self.assertFalse(res.json["active"])

    def _slot(self, days=2, hour=11):
        return (datetime.now() + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")

    def _body(self, services, **extra):
        return {"client_name": "Cliente Prueba", "client_tlf": "600999888", "client_email": "cliente@test.com",
                "datetime_init": self._slot(), "services_ids": services, "worker_id": self.worker_id, **extra}

    def _public_booking(self, services, **extra):
        return self.client.post(getUrl("booking", "local", self.local_id), data=json.dumps(self._body(services, **extra)),
                                content_type="application/json")

    def _staff_booking(self, services, params=None, **extra):
        url = setParams(getUrl("booking"), **params) if params else getUrl("booking")
        return self.client.post(url, headers=self.auth, data=json.dumps(self._body(services, **extra)), content_type="application/json")

    def _existing_booking(self, service_ids, days=2, hour=15, status="C"):
        init = (datetime.now() + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
        booking = BookingModel(datetime_init=init, datetime_end=init + timedelta(minutes=30 * len(service_ids)),
                               client_name="Cliente Previo", client_tlf="600123123", client_email="previo@test.com",
                               status_id=StatusModel.query.filter_by(status=status).first().id, worker_id=self.worker_id,
                               services=[ServiceModel.query.get(i) for i in service_ids])
        db.session.add(booking)
        db.session.commit()
        return booking.id

    def _patch_booking(self, booking_id, **data):
        return self.client.patch(getUrl("booking", booking_id), headers=self.auth, data=json.dumps(data), content_type="application/json")

    def _service_ids(self, booking_id):
        db.session.expire_all()
        return sorted(s.id for s in BookingModel.query.get(booking_id).services)

    # Listados

    def test_inactive_service_is_hidden_from_public_listings(self):
        self._deactivate()

        listing = self.client.get(getUrl("service", "local", self.local_id))
        self.assertEqual([s["id"] for s in listing.json["services"]], [self.kept_id])
        self.assertEqual(listing.json["total"], 1)

        groups = self.client.get(getUrl("work_group", "local", self.local_id, "services")).json["work_groups"]
        self.assertEqual([s["id"] for s in groups[0]["services"]], [self.kept_id])

        group = self.client.get(getUrl("work_group", self.group_id, "services"))
        self.assertEqual([s["id"] for s in group.json["services"]], [self.kept_id])

        workers = self.client.get(getUrl("worker", "local", self.local_id, "work_group")).json["workers"]
        self.assertEqual([s["id"] for s in workers[0]["work_groups"][0]["services"]], [self.kept_id])

        worker = self.client.get(getUrl("worker", self.worker_id, "work_group"))
        self.assertEqual([s["id"] for s in worker.json["work_groups"][0]["services"]], [self.kept_id])

    def test_backoffice_can_list_inactive_services(self):
        self._deactivate()
        both = sorted([self.kept_id, self.retired_id])

        listing = self.client.get(setParams(getUrl("service", "local", self.local_id), include_inactive="true"))
        self.assertEqual({s["id"]: s["active"] for s in listing.json["services"]}, {self.kept_id: True, self.retired_id: False})
        self.assertEqual(listing.json["total"], 2)

        groups = self.client.get(setParams(getUrl("work_group", "local", self.local_id, "services"), include_inactive="true"))
        self.assertEqual(sorted(s["id"] for s in groups.json["work_groups"][0]["services"]), both)

        group = self.client.get(setParams(getUrl("work_group", self.group_id, "services"), include_inactive="true"))
        self.assertEqual(sorted(s["id"] for s in group.json["services"]), both)

        detail = self.client.get(getUrl("service", self.retired_id))
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(detail.json["active"])

    # Activar y desactivar

    def test_update_without_active_keeps_it_inactive_and_it_can_be_reactivated(self):
        self._deactivate()

        res = self.client.put(getUrl("service", self.retired_id), headers=self.auth, data=json.dumps(self._service_body("Permanente")),
                              content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json["active"])

        res = self._set_active(self.retired_id, True)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json["active"])
        self.assertEqual(self._public_booking([self.retired_id]).status_code, 201)

    def test_deactivate_with_pending_bookings_keeps_them_untouched(self):
        booking_id = self._existing_booking([self.retired_id])

        self._deactivate()

        self.assertEqual(self._service_ids(booking_id), [self.retired_id])
        self.assertEqual(BookingModel.query.get(booking_id).status.status, "C")

    def test_deactivate_requires_the_owner_of_the_service(self):
        res = self.client.put(getUrl("service", self.retired_id), data=json.dumps(self._service_body("Permanente", active=False)),
                              content_type="application/json")
        self.assertEqual(res.status_code, 401)

        other = self.client.post(getUrl("local"), data=json.dumps({"name": "Otro-Local", "tlf": "987654321", "email": "otro@test.com",
                                                                   "location": "Europe/Madrid"}),
                                 headers={"Authorization": f"Bearer {config_test.ADMIN_TOKEN}"}, content_type="application/json")
        self.locals.append(other.json["local"]["id"])
        res = self._set_active(self.retired_id, False, headers={"Authorization": f"Bearer {other.json['refresh_token']}"})
        self.assertEqual(res.status_code, 403)
        self.assertTrue(ServiceModel.query.get(self.retired_id).active)

    # Reservas nuevas

    def test_inactive_service_cannot_be_booked_by_a_client(self):
        self._deactivate()

        self.assertEqual(self._public_booking([self.retired_id]).status_code, 404)
        self.assertEqual(self._public_booking([self.kept_id, self.retired_id]).status_code, 404)
        self.assertEqual(BookingModel.query.count(), 0)

        self.assertEqual(self._public_booking([self.kept_id]).status_code, 201)

    def test_staff_cannot_book_an_inactive_service_unless_the_owner_forces_it(self):
        self._deactivate()

        self.assertEqual(self._staff_booking([self.retired_id]).status_code, 404)
        forced = self._staff_booking([self.retired_id], params={"force": "true"})
        self.assertEqual(forced.status_code, 201, forced.json)

    # Reservas que ya tenían el servicio

    def test_existing_booking_can_be_modified_keeping_its_inactive_service(self):
        booking_id = self._existing_booking([self.retired_id])
        self._deactivate()

        res = self._patch_booking(booking_id, datetime_init=self._slot(days=3, hour=12))
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(self._service_ids(booking_id), [self.retired_id])

        res = self._patch_booking(booking_id, services_ids=[self.retired_id, self.kept_id])
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(self._service_ids(booking_id), sorted([self.retired_id, self.kept_id]))

    def test_changing_the_duration_of_an_inactive_service_updates_its_pending_bookings(self):
        booking_id = self._existing_booking([self.retired_id])
        self._deactivate()

        res = self.client.put(getUrl("service", self.retired_id), headers=self.auth,
                              data=json.dumps(self._service_body("Permanente", duration=45)), content_type="application/json")

        self.assertEqual(res.status_code, 200, res.json)
        db.session.expire_all()
        booking = BookingModel.query.get(booking_id)
        self.assertEqual(booking.datetime_end - booking.datetime_init, timedelta(minutes=45))

    def test_inactive_service_cannot_be_added_to_an_existing_booking(self):
        booking_id = self._existing_booking([self.kept_id])
        self._deactivate()

        res = self._patch_booking(booking_id, services_ids=[self.kept_id, self.retired_id])

        self.assertEqual(res.status_code, 404)
        self.assertEqual(self._service_ids(booking_id), [self.kept_id])

    # Borrado definitivo

    def test_delete_is_refused_while_the_inactive_service_has_pending_bookings(self):
        self._existing_booking([self.retired_id])
        self._deactivate()

        res = self.client.delete(getUrl("service", self.retired_id), headers=self.fresh_auth)

        self.assertEqual(res.status_code, 409)
        self.assertIsNotNone(ServiceModel.query.get(self.retired_id))

    def test_delete_once_its_bookings_are_over(self):
        booking_id = self._existing_booking([self.retired_id, self.kept_id], days=-5, status="D")
        self._deactivate()

        res = self.client.delete(getUrl("service", self.retired_id), headers=self.fresh_auth)

        self.assertEqual(res.status_code, 204, res.data)
        db.session.expire_all()
        self.assertIsNone(ServiceModel.query.get(self.retired_id))
        self.assertEqual(self._service_ids(booking_id), [self.kept_id])
