"""Endurecimiento de los endpoints de reservas del backoffice (#270).

1. Un token de cliente (rol `U`, el del enlace del email) o de admin en un endpoint del personal da 403, nunca un 500 ni datos.
2. Deshacer una ausencia de una cita futura (solo posible tras un `force` de la dueña) comprueba el hueco y escribe dentro del lock de Redis del alta.
3. Marcar o deshacer una ausencia es un cambio condicional: si otra petición cambió el estado a la vez, 409 y gana la primera.
"""
import datetime
from unittest import mock

import globals as g
from app import db
from helpers.error.LocalError.LocalOverloadedException import LocalOverloadedException
from helpers.security import generateTokens
from models.booking import BookingModel
from tests.integration.test_absent import A, AbsentCase, at

import resources.booking as booking_resource


class TestNonStaffSessions(AbsentCase):

    def customer(self, booking_id, role=g.USER_ROLE):
        return {'Authorization': f'Bearer {generateTokens(A, A, user_role=role, user_id=booking_id)}'}

    def test_a_customer_token_is_403_on_every_staff_booking_endpoint(self):
        b = self.booking('C', at(2))
        h = self.customer(b)
        calls = [('get', f'/api/v1/booking/{b}'), ('put', f'/api/v1/booking/{b}'), ('patch', f'/api/v1/booking/{b}'), ('delete', f'/api/v1/booking/{b}'),
                 ('get', f'/api/v1/booking/confirm/{b}'), ('delete', f'/api/v1/booking/cancel/{b}'), ('get', '/api/v1/booking/all'),
                 ('get', '/api/v1/booking/all/week'), ('get', '/api/v1/booking/all/month')]
        for method, url in calls:
            body = {'client_name': 'Cliente', 'client_email': 'x@example.com', 'client_tlf': '600000000', 'datetime_init': at(3).isoformat(), 'new_status': 'C',
                    'services_ids': [1]} if method in ('put', 'patch') else None
            r = getattr(self.client, method)(url, headers=h, json=body)
            self.assertEqual(r.status_code, 403, (method, url, r.status_code, r.json))
        self.assertEqual(self.status_of(b), 'C')
        self.assertEqual(BookingModel.query.count(), 1)

    def test_the_customer_response_carries_no_booking_data(self):
        b = self.booking('C', at(2))
        r = self.client.delete(f'/api/v1/booking/cancel/{b}', headers=self.customer(b))
        self.assertNotIn('Cliente Secreto', r.get_data(as_text=True))
        self.assertNotIn('secreto@example.com', r.get_data(as_text=True))

    def test_an_admin_role_token_is_403_too(self):
        b = self.booking('C', at(2))
        r = self.client.delete(f'/api/v1/booking/cancel/{b}', headers=self.customer(b, role=g.ADMIN_ROLE))
        self.assertEqual(r.status_code, 403, r.json)
        self.assertEqual(self.status_of(b), 'C')

    def test_the_owner_and_the_workers_still_work(self):
        b = self.booking('C', at(2))
        self.assertEqual(self.client.get(f'/api/v1/booking/{b}', headers=self.owner()).status_code, 200)
        self.assertEqual(self.client.get(f'/api/v1/booking/{b}', headers=self.worker(self.eva)).status_code, 200)
        self.assertEqual(self.client.get(f'/api/v1/booking/{b}', headers=self.worker(self.luis)).status_code, 403)
        self.assertEqual(self.client.delete(f'/api/v1/booking/cancel/{b}', headers=self.worker(self.eva)).status_code, 204)


class TestAbsentUndoLock(AbsentCase):

    def force_absent(self, days=2):
        b = self.booking('C', at(days))
        self.assertEqual(self.put(b, force=True).status_code, 200)
        return b

    def patched(self, **kw):
        calls = []
        wait = mock.Mock(side_effect=lambda *a, **k: calls.append(('wait', a[0], a[1])) or 'u', **kw)
        unreg = mock.Mock(side_effect=lambda *a, **k: calls.append(('unregister', a[0], a[1])))
        return calls, mock.patch('helpers.BookingController.waitAndRegisterBooking', wait), mock.patch('helpers.BookingController.unregisterBooking', unreg)

    def test_undoing_a_future_absence_takes_the_booking_lock_of_that_day_and_releases_it(self):
        b = self.force_absent()
        calls, wait, unreg = self.patched()
        with wait, unreg:
            self.assertEqual(self.delete(b).status_code, 200)
        day = at(2).date()
        self.assertEqual(calls, [('wait', A, day), ('unregister', A, day)])
        self.assertEqual(self.status_of(b), 'C')

    def test_the_lock_is_released_when_the_slot_is_taken(self):
        b = self.force_absent()
        self.booking('C', at(2))
        calls, wait, unreg = self.patched()
        with wait, unreg:
            self.assertEqual(self.delete(b).status_code, 409)
        self.assertEqual([c[0] for c in calls], ['wait', 'unregister'])
        self.assertEqual(self.status_of(b), 'N')

    def test_a_past_absence_needs_no_lock(self):
        b = self.booking('D', at(-1))
        self.put(b)
        calls, wait, unreg = self.patched()
        with wait, unreg:
            r = self.delete(b)
        self.assertEqual((r.status_code, r.json['status']['status']), (200, 'D'))
        self.assertEqual(calls, [])

    def test_an_overloaded_local_is_503_and_changes_nothing(self):
        b = self.force_absent()
        with mock.patch('helpers.BookingController.waitAndRegisterBooking', side_effect=LocalOverloadedException(message='busy')):
            r = self.delete(b)
        self.assertEqual(r.status_code, 503, r.json)
        self.assertEqual(self.status_of(b), 'N')

    def test_the_slot_check_runs_inside_the_lock(self):
        """Una reserva que aparece mientras se espera el lock se ve en la comprobación (el orden es lock → comprobar → escribir)."""
        b = self.force_absent()
        taken = {}

        def wait_then_someone_books(*args, **kwargs):
            taken['id'] = self.booking('C', at(2))
            return 'u'

        with mock.patch('helpers.BookingController.waitAndRegisterBooking', side_effect=wait_then_someone_books), \
                mock.patch('helpers.BookingController.unregisterBooking'):
            r = self.delete(b)
        self.assertEqual(r.status_code, 409, r.json)
        self.assertEqual(self.status_of(b), 'N')


class TestConcurrentStatusChange(AbsentCase):

    def race(self, function, booking_id, new_status):
        """Otra petición cambia el estado justo después de que esta lo leyó y comprobó, y antes de que escriba."""
        original = getattr(booking_resource, function)

        def other_request_wins_first(*args, **kwargs):
            BookingModel.query.filter_by(id=booking_id).update({'status_id': self.status[new_status]})
            db.session.commit()
            return original(*args, **kwargs)

        return mock.patch.object(booking_resource, function, other_request_wins_first)

    def test_marking_absent_loses_against_a_concurrent_cancellation(self):
        b = self.booking('C', at(-1))
        with self.race('markBookingAbsent', b, 'X'):
            r = self.put(b)
        self.assertEqual(r.status_code, 409, r.json)
        self.assertEqual(self.status_of(b), 'X')

    def test_undoing_the_absence_loses_against_a_concurrent_change(self):
        b = self.booking('D', at(-1))
        self.put(b)
        with self.race('unmarkBookingAbsent', b, 'X'):
            r = self.delete(b)
        self.assertEqual(r.status_code, 409, r.json)
        self.assertEqual(self.status_of(b), 'X')

    def test_without_a_race_both_directions_still_work_and_update_the_timestamp(self):
        b = self.booking('C', at(-1))
        before = BookingModel.query.get(b).datetime_updated
        self.assertEqual(self.put(b).status_code, 200)
        db.session.expire_all()
        self.assertGreater(BookingModel.query.get(b).datetime_updated, before)
        self.assertEqual(self.delete(b).status_code, 200)
        self.assertEqual(self.status_of(b), 'D')


class TestMissingBooking(AbsentCase):
    """#278: `PATCH /booking/{id}` de una reserva que no existe daba 500 (se leía `uuid_log` antes de comprobarlo)."""

    def test_patch_of_a_missing_booking_is_404_for_the_owner_and_for_a_worker(self):
        for headers in (self.owner(), self.worker(self.eva)):
            r = self.client.patch('/api/v1/booking/999999', json={'client_name': 'Cliente'}, headers=headers)
            self.assertEqual(r.status_code, 404, r.json)
            self.assertIn('999999', r.json['message'])

    def test_put_and_delete_of_a_missing_booking_are_404_too(self):
        body = {'client_name': 'Cliente', 'client_email': 'x@example.com', 'client_tlf': '600000000', 'datetime_init': at(3).isoformat(), 'new_status': 'C', 'services_ids': [1]}
        self.assertEqual(self.client.put('/api/v1/booking/999999', json=body, headers=self.owner()).status_code, 404)
        self.assertEqual(self.client.delete('/api/v1/booking/999999', headers=self.owner()).status_code, 404)

    def test_patch_of_an_existing_booking_keeps_working(self):
        b = self.booking('C', at(3))
        r = self.client.patch(f'/api/v1/booking/{b}', json={'client_name': 'Nombre Nuevo'}, headers=self.owner())
        self.assertNotEqual(r.status_code, 500, r.json)
        self.assertNotIn('The booking', (r.json or {}).get('message', ''))  # no es el 404 de «reserva inexistente»
