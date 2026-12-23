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
from tests.config_test import config_test, getUrl


class TestWorkGroupActive(TestCase):
    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.admin_token = config_test.ADMIN_TOKEN

        local_data = {
            "name": "Local-Active-Test",
            "tlf": "123456789",
            "email": "active@test.com",
            "location": "Europe/Madrid",
        }
        res = self.client.post(
            getUrl("local"),
            data=json.dumps(local_data),
            headers={"Authorization": f"Bearer {self.admin_token}"},
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201)
        self.local_id = res.json["local"]["id"]
        self.refresh_token = res.json["refresh_token"]
        self.locals.append(self.local_id)

        # Dos grupos de trabajo: uno permanecerá activo y otro se desactivará
        r1 = self.client.post(
            getUrl("work_group"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({"name": "Grupo Activo", "description": "Activo"}),
            content_type="application/json",
        )
        self.assertEqual(r1.status_code, 201)
        self.assertTrue(r1.json["active"])
        self.wg_active_id = r1.json["id"]

        r2 = self.client.post(
            getUrl("work_group"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({"name": "Grupo Inactivo", "description": "Obsoleto"}),
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 201)
        self.assertTrue(r2.json["active"])
        self.wg_inactive_id = r2.json["id"]

        # Un servicio en cada grupo
        s1 = self.client.post(
            getUrl("service"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({
                "name": "Corte Activo",
                "duration": 30,
                "price": 17.0,
                "work_group": self.wg_active_id,
            }),
            content_type="application/json",
        )
        self.assertEqual(s1.status_code, 201)
        self.service_active_id = s1.json["id"]

        s2 = self.client.post(
            getUrl("service"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({
                "name": "Corte Inactivo",
                "duration": 45,
                "price": 17.0,
                "work_group": self.wg_inactive_id,
            }),
            content_type="application/json",
        )
        self.assertEqual(s2.status_code, 201)
        self.service_inactive_id = s2.json["id"]

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def _deactivate_group(self):
        res = self.client.put(
            getUrl("work_group", self.wg_inactive_id),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({
                "name": "Grupo Inactivo",
                "description": "Obsoleto",
                "active": False,
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json["active"])

    def test_inactive_work_group_hidden_from_work_group_and_service_listings(self):
        self._deactivate_group()

        # PUT sin campo active no debe reactivar el grupo inactivo
        res_put = self.client.put(
            getUrl("work_group", self.wg_inactive_id),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
            data=json.dumps({"name": "Grupo Inactivo", "description": "Renombrado"}),
            content_type="application/json",
        )
        self.assertEqual(res_put.status_code, 200)
        self.assertFalse(res_put.json["active"])

        # GET /work_group/local/<local_id>
        res_wg = self.client.get(getUrl("work_group", "local", self.local_id))
        self.assertEqual(res_wg.status_code, 200)
        self.assertEqual([w["id"] for w in res_wg.json["work_groups"]], [self.wg_active_id])
        self.assertEqual(res_wg.json["total"], 1)

        # GET /work_group/local/<local_id>?include_inactive=true
        res_wg_all = self.client.get(
            getUrl("work_group", "local", self.local_id) + "?include_inactive=true"
        )
        self.assertEqual(res_wg_all.status_code, 200)
        self.assertEqual(
            sorted(w["id"] for w in res_wg_all.json["work_groups"]),
            sorted([self.wg_active_id, self.wg_inactive_id]),
        )

        # GET /work_group/local/<local_id>/workers
        res_wg_w = self.client.get(getUrl("work_group", "local", self.local_id, "workers"))
        self.assertEqual(res_wg_w.status_code, 200)
        self.assertEqual([w["id"] for w in res_wg_w.json["work_groups"]], [self.wg_active_id])

        # GET /work_group/local/<local_id>/services
        res_wg_s = self.client.get(getUrl("work_group", "local", self.local_id, "services"))
        self.assertEqual(res_wg_s.status_code, 200)
        self.assertEqual([w["id"] for w in res_wg_s.json["work_groups"]], [self.wg_active_id])

        # GET /work_group/workers (autenticado)
        res_priv = self.client.get(
            getUrl("work_group", "workers"),
            headers={"Authorization": f"Bearer {self.refresh_token}"},
        )
        self.assertEqual(res_priv.status_code, 200)
        self.assertEqual([w["id"] for w in res_priv.json["work_groups"]], [self.wg_active_id])

        # GET /service/local/<local_id> no debe incluir servicios del grupo inactivo
        res_srv = self.client.get(getUrl("service", "local", self.local_id))
        self.assertEqual(res_srv.status_code, 200)
        self.assertEqual([s["id"] for s in res_srv.json["services"]], [self.service_active_id])
        self.assertEqual(res_srv.json["total"], 1)

    def test_booking_service_from_inactive_work_group_rejected(self):
        # Añadir horario y trabajador para que el único fallo posible sea el grupo inactivo
        for wd in WeekdayModel.query.all():
            db.session.add(
                TimetableModel(
                    local_id=self.local_id,
                    weekday_id=wd.id,
                    opening_time=datetime.strptime("09:00", "%H:%M").time(),
                    closing_time=datetime.strptime("21:00", "%H:%M").time(),
                )
            )
        worker = WorkerModel(name="Barbero", last_name="Test")
        wg_inactive = WorkGroupModel.query.get(self.wg_inactive_id)
        worker.work_groups.append(wg_inactive)
        db.session.add(worker)
        db.session.commit()

        # Reserva histórica previa sobre el servicio del grupo que se va a desactivar
        confirmed = StatusModel.query.filter_by(status="C").first()
        srv_inactive = ServiceModel.query.get(self.service_inactive_id)
        past_init = datetime.now() - timedelta(days=5)
        historic = BookingModel(
            datetime_init=past_init,
            datetime_end=past_init + timedelta(minutes=45),
            client_name="Cliente Historico",
            client_tlf="600123123",
            client_email="hist@test.com",
            status_id=confirmed.id,
            worker_id=worker.id,
            services=[srv_inactive],
        )
        db.session.add(historic)
        db.session.commit()
        historic_id = historic.id

        self._deactivate_group()

        # Intentar crear una reserva nueva sobre el servicio del grupo inactivo -> 404
        future_dt = (datetime.now() + timedelta(days=2)).replace(hour=11, minute=0, second=0, microsecond=0)
        res_booking = self.client.post(
            getUrl("booking", "local", self.local_id),
            data=json.dumps({
                "datetime_init": future_dt.strftime("%Y-%m-%d %H:%M"),
                "client_name": "Cliente Nuevo",
                "client_tlf": "600999888",
                "client_email": "nuevo@test.com",
                "services_ids": [self.service_inactive_id],
                "worker_id": worker.id,
            }),
            content_type="application/json",
        )
        self.assertEqual(res_booking.status_code, 404)

        # La reserva histórica sigue intacta en BD con su servicio
        stored = BookingModel.query.get(historic_id)
        self.assertIsNotNone(stored)
        self.assertEqual([s.id for s in stored.services], [self.service_inactive_id])
