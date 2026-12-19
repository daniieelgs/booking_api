"""Estado «Ausente» (#249): `PUT/DELETE /api/v1/booking/absent/{id}`.

Quién puede (peluquero de la reserva o dueña del local), cuándo (en cualquier momento, desde confirmada o hecha), que deshacer devuelva el estado
correcto sin pisar un hueco ya ocupado, que una ausencia sea un estado final, que no se envíe nada al cliente y que el paso automático a «hecha» no la pise.
"""
import datetime
import pytz
from unittest import mock

from flask_testing import TestCase

import globals as g
from app import create_app, db
from helpers.BookingController import getBookings
from helpers.security import generateTokens
from models.booking import BookingModel
from models.local import LocalModel
from models.status import StatusModel
from models.user_session import UserSessionModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.config_test import config_test
from tests.unit.log_support import capture_logs

A, B = 'a' * 32, 'b' * 32
URL = '/api/v1/booking/absent'
HOUR = datetime.timedelta(hours=1)


def at(days, hour=10):
    """Fecha de hoy desplazada `days` días (negativo = pasado), a una hora redonda: reloj de pared del local."""
    day = datetime.datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    return day + datetime.timedelta(days=days)


class AbsentCase(TestCase):

    def create_app(self):
        return create_app(config_test)

    def setUp(self):
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.addCleanup(self.cleanup_db)
        config_test.config(db=db)
        if not UserSessionModel.query.filter_by(user=g.WORKER_ROLE).first():
            db.session.add(UserSessionModel(user=g.WORKER_ROLE, name='Worker'))
        self.workers = {}
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid', password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            db.session.add(group)
            db.session.flush()
            for name in ('Eva', 'Luis') if local_id == A else ('Otra',):
                worker = WorkerModel(name=name, last_name=None)
                db.session.add(worker)
                db.session.flush()
                db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
                self.workers.setdefault(local_id, []).append(worker.id)
        db.session.commit()
        self.eva, self.luis = self.workers[A]
        self.status = {s.status: s.id for s in StatusModel.query.all()}

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()

    # ---- ayudas ----

    def booking(self, status, init, worker=None, minutes=30):
        worker = worker or self.eva
        b = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=minutes), status_id=self.status[status], client_name='Cliente Secreto',
                         client_tlf='600111222', client_email='secreto@example.com', comment='no copiar', worker_id=worker,
                         datetime_created=init - datetime.timedelta(days=2), datetime_updated=init)
        db.session.add(b)
        db.session.commit()
        return b.id

    def owner(self, local_id=A):
        return {'Authorization': f'Bearer {generateTokens(local_id, local_id)}'}

    def worker(self, worker_id, local_id=A):
        return {'Authorization': f'Bearer {generateTokens(local_id, local_id, user_role=g.WORKER_ROLE, user_id=worker_id)}'}

    def put(self, booking_id, headers=None, force=False):
        return self.client.put(f'{URL}/{booking_id}' + ('?force=true' if force else ''), headers=headers or self.owner())

    def delete(self, booking_id, headers=None):
        return self.client.delete(f'{URL}/{booking_id}', headers=headers or self.owner())

    def status_of(self, booking_id):
        db.session.expire_all()
        return BookingModel.query.get(booking_id).status.status


class TestPermissions(AbsentCase):

    def test_without_a_token_it_is_401(self):
        b = self.booking('C', at(-1))
        self.assertEqual(self.client.put(f'{URL}/{b}').status_code, 401)
        self.assertEqual(self.client.delete(f'{URL}/{b}').status_code, 401)

    def test_the_owner_can_mark_any_booking_of_her_local(self):
        for worker in (self.eva, self.luis):
            b = self.booking('D', at(-1), worker=worker)
            self.assertEqual(self.put(b).status_code, 200)
            self.assertEqual(self.status_of(b), 'N')

    def test_a_worker_can_mark_only_her_own_bookings(self):
        mine, other = self.booking('C', at(-1), worker=self.eva), self.booking('C', at(-1), worker=self.luis)
        self.assertEqual(self.put(mine, self.worker(self.eva)).status_code, 200)
        self.assertEqual(self.put(other, self.worker(self.eva)).status_code, 403)
        self.assertEqual((self.status_of(mine), self.status_of(other)), ('N', 'C'))

    def test_a_worker_cannot_undo_the_absence_of_another_worker(self):
        b = self.booking('D', at(-1), worker=self.luis)
        self.put(b)
        self.assertEqual(self.delete(b, self.worker(self.eva)).status_code, 403)
        self.assertEqual(self.status_of(b), 'N')

    def test_another_local_gets_403_and_changes_nothing(self):
        b = self.booking('C', at(-1))
        self.assertEqual(self.put(b, self.owner(B)).status_code, 403)
        self.assertEqual(self.put(b, self.worker(self.workers[B][0], B)).status_code, 403)
        self.assertEqual(self.status_of(b), 'C')
        self.put(b)
        self.assertEqual(self.delete(b, self.owner(B)).status_code, 403)
        self.assertEqual(self.status_of(b), 'N')

    def test_a_customer_session_is_not_staff(self):
        b = self.booking('C', at(-1))
        customer = {'Authorization': f'Bearer {generateTokens(A, A, user_role=g.USER_ROLE, user_id=b)}'}
        self.assertEqual(self.put(b, customer).status_code, 403)
        self.assertEqual(self.status_of(b), 'C')

    def test_a_booking_that_does_not_exist_is_404(self):
        self.assertEqual(self.put(999999).status_code, 404)
        self.assertEqual(self.delete(999999).status_code, 404)


class TestTransitions(AbsentCase):

    def test_confirmed_and_done_past_bookings_can_be_marked(self):
        for status, days in (('C', -2), ('D', -2), ('C', -1)):
            with self.subTest(status=status, days=days):
                b = self.booking(status, at(days, hour=14))
                r = self.put(b)
                self.assertEqual((r.status_code, r.json['status']['status']), (200, 'N'), r.json)

    def test_a_future_booking_is_refused_without_force_and_allowed_to_the_owner_with_it(self):
        b = self.booking('C', at(3))
        self.assertEqual(self.put(b).status_code, 409)
        self.assertEqual(self.put(b, force=False).status_code, 409)
        self.assertEqual(self.status_of(b), 'C')
        r = self.put(b, force=True)
        self.assertEqual((r.status_code, r.json['status']['status']), (200, 'N'), r.json)

    def test_a_booking_that_has_not_ended_yet_counts_as_future(self):
        # Hora de reloj del local (Europe/Madrid), no la del proceso: en CI el reloj es UTC y la prueba fallaba en invierno.
        now = datetime.datetime.now(pytz.timezone('Europe/Madrid')).replace(tzinfo=None)
        running = self.booking('C', now - datetime.timedelta(minutes=5), minutes=60)
        self.assertEqual(self.put(running).status_code, 409)
        ended = self.booking('C', now - datetime.timedelta(minutes=90), minutes=60, worker=self.luis)
        self.assertEqual(self.put(ended).status_code, 200)

    def test_force_is_ignored_for_a_worker(self):
        b = self.booking('C', at(3))
        self.assertEqual(self.put(b, self.worker(self.eva), force=True).status_code, 409)
        self.assertEqual(self.status_of(b), 'C')

    def test_force_does_not_skip_the_other_rules(self):
        pending, other_local = self.booking('P', at(3)), self.booking('C', at(3))
        self.assertEqual(self.put(pending, force=True).status_code, 409)
        self.assertEqual(self.put(other_local, self.owner(B), force=True).status_code, 403)
        self.assertEqual(self.put(other_local, self.worker(self.luis), force=True).status_code, 403)

    def test_pending_and_cancelled_are_refused_with_409(self):
        for status in ('P', 'X'):
            b = self.booking(status, at(-1))
            self.assertEqual(self.put(b).status_code, 409)
            self.assertEqual(self.status_of(b), status)

    def test_marking_twice_is_idempotent(self):
        b = self.booking('D', at(-1))
        self.assertEqual(self.put(b).status_code, 200)
        with capture_logs() as logs:
            self.assertEqual(self.put(b).status_code, 200)
            self.assertEqual(logs.entries(event='booking.absent_marked'), [])
        self.assertEqual(self.status_of(b), 'N')

    def test_undoing_a_past_absence_returns_to_done_and_a_future_one_to_confirmed(self):
        past, future = self.booking('C', at(-1)), self.booking('C', at(2))
        self.put(past), self.put(future, force=True)
        self.assertEqual(self.delete(past).json['status']['status'], 'D')
        self.assertEqual(self.delete(future).json['status']['status'], 'C')

    def test_undoing_a_future_absence_is_refused_if_the_slot_was_taken_meanwhile(self):
        b = self.booking('C', at(2))
        self.put(b, force=True)
        taken = self.booking('C', at(2))  # el hueco quedó libre y lo ocupó otra reserva del mismo peluquero
        r = self.delete(b)
        self.assertEqual(r.status_code, 409, r.json)
        self.assertEqual((self.status_of(b), self.status_of(taken)), ('N', 'C'))

    def test_undoing_is_allowed_when_another_worker_is_at_that_time(self):
        b = self.booking('C', at(2))
        self.put(b, force=True)
        self.booking('C', at(2), worker=self.luis)
        self.assertEqual(self.delete(b).status_code, 200)

    def test_undoing_a_booking_that_is_not_absent_is_409(self):
        b = self.booking('C', at(1))
        self.assertEqual(self.delete(b).status_code, 409)

    def test_the_absence_frees_the_slot_for_the_worker(self):
        b = self.booking('C', at(2))
        self.put(b, force=True)
        db.session.expire_all()
        found = getBookings(A, at(2), at(2) + HOUR, status=['C', 'P'], worker_id=self.eva, lock=False)
        self.assertEqual(found, [])


class TestFinalState(AbsentCase):

    def test_an_absent_booking_cannot_be_cancelled_or_modified(self):
        b = self.booking('D', at(-1))
        self.put(b)
        self.assertEqual(self.client.delete(f'/api/v1/booking/cancel/{b}', headers=self.owner()).status_code, 409)
        self.assertEqual(self.client.patch(f'/api/v1/booking/{b}', headers=self.owner(), json={'client_name': 'Otro Nombre'}).status_code, 409)
        self.assertEqual(self.status_of(b), 'N')

    def test_nothing_is_sent_to_the_customer(self):
        b = self.booking('C', at(-1))
        with mock.patch('resources.booking.send_cancelled_mail_async') as cancelled, mock.patch('resources.booking.send_confirmed_mail_async') as confirmed, \
                mock.patch('helpers.BookingController.send_cancelled_mail_async', create=True) as cancelled2:
            self.put(b)
            self.delete(b)
        for sender in (cancelled, confirmed, cancelled2):
            sender.assert_not_called()

    def test_the_status_catalog_lists_the_new_state(self):
        r = self.client.get('/api/v1/booking/status')
        self.assertIn(('N', 'Absent'), [(s['status'], s['name']) for s in r.json])


class TestAutomaticDoneDoesNotOverwrite(AbsentCase):
    """`getBookings` pasa a «hecha» las reservas pasadas; solo debe hacerlo con las confirmadas y pendientes."""

    def fetch(self):
        db.session.expire_all()
        return {b.id: b.status.status for b in getBookings(A, at(-10), at(1), lock=False)}

    def test_confirmed_and_pending_past_bookings_become_done(self):
        c, p = self.booking('C', at(-3)), self.booking('P', at(-3, hour=12))
        found = self.fetch()
        self.assertEqual((found[c], found[p]), ('D', 'D'))

    def test_an_absent_booking_keeps_its_state(self):
        n = self.booking('N', at(-3))
        self.assertEqual(self.fetch()[n], 'N')
        self.assertEqual(self.status_of(n), 'N')

    def test_a_cancelled_booking_keeps_its_state(self):
        x = self.booking('X', at(-3))
        self.assertEqual(self.fetch()[x], 'X')
        self.assertEqual(self.status_of(x), 'X')


class TestLogging(AbsentCase):

    def test_the_events_carry_who_did_it_and_no_personal_data(self):
        b = self.booking('C', at(-1))
        with capture_logs() as logs:
            self.put(b, self.worker(self.eva))
            self.delete(b)
            marked, unmarked, raw = logs.entries(event='booking.absent_marked'), logs.entries(event='booking.absent_unmarked'), logs.raw()
        self.assertEqual((len(marked), len(unmarked)), (1, 1))
        self.assertEqual(marked[0]['data']['worker_id'], self.eva)
        self.assertIsNone((unmarked[0].get('data') or {}).get('worker_id'))  # la dueña: el log omite los campos nulos
        for secret in ('Cliente Secreto', '600111222', 'secreto@example.com'):
            self.assertNotIn(secret, raw)

class TestUpdateEndpointsRespectTheAbsentState(AbsentCase):
    """`PUT`/`PATCH /booking/{id}` del local aceptaban `new_status` libre: no pueden saltarse las reglas de la ausencia."""

    def patch(self, booking_id, body):
        return self.client.patch(f'/api/v1/booking/{booking_id}', headers=self.owner(), json=body)

    def test_new_status_absent_through_patch_is_refused_from_any_state(self):
        for status in ('P', 'X', 'C', 'D'):
            b = self.booking(status, at(-1))
            with self.subTest(status=status):
                self.assertEqual(self.patch(b, {'new_status': 'N'}).status_code, 409)
                self.assertEqual(self.status_of(b), status)

    def test_an_absent_booking_cannot_be_patched_or_changed_back_through_the_update_endpoint(self):
        b = self.booking('C', at(-1))
        self.put(b)
        self.assertEqual(self.patch(b, {'client_name': 'Otro Nombre'}).status_code, 409)
        self.assertEqual(self.patch(b, {'new_status': 'C'}).status_code, 409)
        self.assertEqual(self.status_of(b), 'N')

    def test_the_status_row_missing_is_not_a_crash_inside_the_controller(self):
        from helpers.BookingController import changeBookingStatus
        b = BookingModel.query.get(self.booking('C', at(-1)))
        StatusModel.query.filter_by(status='N').delete()
        db.session.commit()
        from helpers.error.StatusError.StatusNotFoundException import StatusNotFoundException
        with self.assertRaises(StatusNotFoundException):
            changeBookingStatus(b, 'N')

