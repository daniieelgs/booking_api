"""Buscador de clientes del backoffice (#267): `GET /client/search` y `GET /client/{id}`, y el cambio de contrato de `GET /booking/all` para el peluquero.

Lo que se vigila: se encuentra por nombre, correo y teléfono sin rango de fechas; los comodines escritos son texto; nunca sale nada de otro local; la dueña ve todo el local y un
peluquero solo a los clientes con reservas suyas y los datos que salen de ellas (jamás los de otro peluquero); la paginación no repite ni salta; el límite de peticiones
frena; y el texto buscado no llega a los logs.
"""
import datetime
import json
from unittest import mock

from flask_testing import TestCase

import globals as g
from app import create_app, db
from helpers import ClientSearch, RateLimit
from helpers.security import generateTokens
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from models.user_session import UserSessionModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.config_test import config_test
from tests.unit.log_support import capture_logs

A, B = 'a' * 32, 'b' * 32
SEARCH, CLIENT = '/api/v1/client/search', '/api/v1/client'


def at(days, hour=10):
    day = datetime.datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    return day + datetime.timedelta(days=days)


class SearchCase(TestCase):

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
        self.workers, self.services = {}, {}
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid', password='x'))
            group = WorkGroupModel(name='G', local_id=local_id)
            db.session.add(group)
            db.session.flush()
            service = ServiceModel(name='Corte' if local_id == A else 'Tinte', duration=30, price=15.0, work_group_id=group.id)
            db.session.add(service)
            db.session.flush()
            self.services[local_id] = service.id
            for name in ('Eva', 'Luis') if local_id == A else ('Otra',):
                worker = WorkerModel(name=name, last_name='Gil')
                db.session.add(worker)
                db.session.flush()
                db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=worker.id))
                self.workers.setdefault(local_id, []).append(worker.id)
        db.session.commit()
        self.eva, self.luis = self.workers[A]
        self.status = {s.status: s.id for s in StatusModel.query.all()}
        RateLimit.reset_memory()
        for name, value in (('CLIENT_SEARCH_RATE_PER_MINUTE', 1000),):
            patcher = mock.patch.object(g, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cleanup_db(self):
        db.session.remove()
        db.drop_all()

    # ---- ayudas ----

    def owner(self, local_id=A):
        return {'Authorization': f'Bearer {generateTokens(local_id, local_id)}'}

    def worker(self, worker_id, local_id=A):
        return {'Authorization': f'Bearer {generateTokens(local_id, local_id, user_role=g.WORKER_ROLE, user_id=worker_id)}'}

    def client_row(self, phone, local_id=A):
        row = ClientModel(local_id=local_id, phone_norm=phone, datetime_created=datetime.datetime(2030, 1, 1))
        db.session.add(row)
        db.session.commit()
        return row.id

    def book(self, client_id, init, status='D', name='Maria Lopez', email='maria@example.com', tlf='600111222', worker=None, local_id=A, minutes=30):
        worker = worker or (self.eva if local_id == A else self.workers[B][0])
        booking = BookingModel(datetime_init=init, datetime_end=init + datetime.timedelta(minutes=minutes), status_id=self.status[status], client_name=name, client_tlf=tlf,
                               client_email=email, comment='no copiar', worker_id=worker, client_id=client_id, datetime_created=init - datetime.timedelta(days=2), datetime_updated=init)
        db.session.add(booking)
        db.session.flush()
        db.session.add(ServiceBookingModel(service_id=self.services[local_id], booking_id=booking.id))
        db.session.commit()
        return booking.id

    def search(self, q, headers=None, **params):
        """`POST` con el texto en el cuerpo. `q` se escribe percent-encoded por comodidad (`mar%20lop`); `None` = sin `q`."""
        from urllib.parse import unquote
        body = dict(params) if q is None else {'q': unquote(q), **params}
        return self.client.post(SEARCH, headers=headers or self.owner(), data=json.dumps(body), content_type='application/json')

    def names(self, response):
        self.assertEqual(response.status_code, 200, response.json)
        return [c['name'] for c in response.json['clients']]

    def ids(self, response):
        self.assertEqual(response.status_code, 200, response.json)
        return [c['client_id'] for c in response.json['clients']]


class TestFinding(SearchCase):

    def setUp(self):
        super().setUp()
        self.maria = self.client_row('34600111222')
        self.book(self.maria, at(-30), name='Maria Lopez', email='maria.lopez@example.com', tlf='600111222')
        self.juan = self.client_row('34699888777')
        self.book(self.juan, at(-10), name='Juan Pérez', email='zeta.juan@example.com', tlf='699888777')

    def test_by_name_each_word_must_start_a_word_of_the_name(self):
        self.assertEqual(self.names(self.search('Lopez')), ['Maria Lopez'])
        self.assertEqual(self.names(self.search('mar%20lop')), ['Maria Lopez'])
        self.assertEqual(self.names(self.search('lopez%20maria')), ['Maria Lopez'])
        self.assertEqual(self.names(self.search('ria')), [])  # en medio de una palabra: no
        self.assertEqual(self.names(self.search('juan')), ['Juan Pérez'])

    def test_by_email_prefix_and_a_single_word_also_matches_the_start_of_an_email(self):
        self.assertEqual(self.names(self.search('maria.lopez@exa')), ['Maria Lopez'])
        self.assertEqual(self.names(self.search('zeta')), ['Juan Pérez'])  # no está en el nombre, sí al principio de su correo
        self.assertEqual(self.names(self.search('example.com@')), [])
        self.assertEqual(self.names(self.search('lopez@example')), [])  # prefijo, no «contiene»

    def test_by_phone_prefix_suffix_or_with_the_country_code(self):
        for q in ('600111', '111222', '%2B34%20600%20111%20222', '34600111', '600-111-222'):
            with self.subTest(q=q):
                self.assertEqual(self.names(self.search(q)), ['Maria Lopez'])
        self.assertEqual(self.names(self.search('0111')), [])  # en medio: no

    def test_it_needs_no_date_range_and_finds_old_bookings(self):
        old = self.client_row('34611000000')
        self.book(old, at(-500), name='Antigua Clienta', email='antigua@example.com', tlf='611000000')
        self.assertEqual(self.names(self.search('antigua')), ['Antigua Clienta'])

    def test_wildcards_typed_by_the_person_are_plain_text(self):
        for q in ('%25%25%25', '___', 'Lo_ez', 'L%25z'):
            with self.subTest(q=q):
                self.assertEqual(self.names(self.search(q)), [])
        odd = self.client_row('34622000000')
        self.book(odd, at(-1), name='100%_real', email='x@example.com', tlf='622000000')
        self.assertEqual(self.names(self.search('100%25_r')), ['100%_real'])

    def test_too_short_or_too_long_or_badly_ranged_is_422(self):
        for q in ('ab', '%20%20a%20%20', '12', '', 'x' * 71):
            with self.subTest(q=q):
                self.assertEqual(self.search(q).status_code, 422)
        self.assertEqual(self.search(None).status_code, 422)
        huge = ClientSearch.encode_cursor(datetime.datetime(2030, 1, 1), 10 ** 30)
        for params in ({'limit': 0}, {'limit': 51}, {'limit': 'x'}, {'cursor': '!!!'}, {'cursor': 'e30'}, {'cursor': huge}):
            with self.subTest(params=params):
                self.assertEqual(self.search('maria', **params).status_code, 422)

    def test_the_most_recent_visit_comes_first(self):
        self.assertEqual(self.names(self.search('example.com@')), [])
        both = self.client_row('34633000000')
        self.book(both, at(-1), name='Maria Reciente', email='r@example.com', tlf='633000000')
        self.assertEqual(self.names(self.search('maria')), ['Maria Reciente', 'Maria Lopez'])

    def test_nothing_of_another_local_comes_out(self):
        other = self.client_row('34600111222', local_id=B)  # el mismo teléfono, otro local: otro cliente
        self.book(other, at(-5), name='Maria Otra Sede', email='maria@otra.com', tlf='600111222', local_id=B)
        found = self.search('maria')
        self.assertEqual(self.names(found), ['Maria Lopez'])
        self.assertNotIn('Otra Sede', json.dumps(found.json))
        self.assertEqual(self.names(self.search('maria', headers=self.owner(B))), ['Maria Otra Sede'])

    def test_a_booking_wrongly_linked_to_a_client_of_another_local_is_ignored(self):
        foreign = self.client_row('34655000000', local_id=B)
        self.book(foreign, at(-2), name='Maria Mal Enlazada', email='m@example.com', tlf='655000000', local_id=A)
        self.assertNotIn('Maria Mal Enlazada', self.names(self.search('maria')))

    def test_bookings_without_a_client_are_not_searchable_and_do_not_break_it(self):
        self.book(None, at(-3), name='Maria Sin Ficha', email='sf@example.com', tlf='12')
        self.assertEqual(self.names(self.search('maria')), ['Maria Lopez'])


class TestSummary(SearchCase):

    def test_visits_last_visit_next_booking_and_the_latest_contact_data(self):
        cid = self.client_row('34600111222')
        first = self.book(cid, at(-60), status='D', name='Maria L', email='vieja@example.com', tlf='600111222')
        passed_confirmed = self.book(cid, at(-20), status='C')   # ya pasada: el sistema la da por hecha
        self.book(cid, at(-15), status='X')                       # cancelada: no cuenta
        self.book(cid, at(-10), status='N')                       # ausente: no cuenta como visita
        nxt = self.book(cid, at(5), status='C', name='Maria Lopez', email='nueva@example.com', tlf='+34 600 111 222')
        self.book(cid, at(9), status='C', name='Maria Lopez', email='nueva@example.com', tlf='+34 600 111 222')  # la última que creó: sus datos son los vigentes
        client = self.search('maria').json['clients'][0]
        self.assertEqual(client['visits'], 2)
        self.assertEqual(client['last_booking']['id'], passed_confirmed)
        self.assertEqual(client['next_booking']['id'], nxt)  # la más próxima de las futuras, no la última
        self.assertEqual((client['name'], client['email'], client['phone']), ('Maria Lopez', 'nueva@example.com', '+34 600 111 222'))
        self.assertNotEqual(client['last_booking']['id'], first)

    def test_a_client_with_no_visits_yet_has_nulls(self):
        cid = self.client_row('34600111222')
        self.book(cid, at(3), status='C')
        client = self.search('maria').json['clients'][0]
        self.assertEqual((client['visits'], client['last_booking']), (0, None))

    def test_the_response_is_a_summary_not_full_bookings(self):
        cid = self.client_row('34600111222')
        self.book(cid, at(-3))
        client = self.search('maria').json['clients'][0]
        self.assertEqual(set(client), {'client_id', 'name', 'email', 'phone', 'visits', 'last_booking', 'next_booking'})
        self.assertNotIn('no copiar', json.dumps(self.search('maria').json))  # el comentario de la reserva no sale


class TestPagination(SearchCase):

    def setUp(self):
        super().setUp()
        self.expected = []
        for i in range(5):
            cid = self.client_row(f'3460011100{i}')
            self.book(cid, at(-10 + i), name=f'Maria Num{i}', email=f'n{i}@example.com', tlf=f'60011100{i}')
            self.expected.insert(0, cid)  # el más reciente primero

    def test_pages_follow_one_another_without_repeating_or_skipping(self):
        seen, cursor, pages = [], None, 0
        while True:
            r = self.search('maria', limit=2, **({'cursor': cursor} if cursor else {}))
            self.assertEqual(r.status_code, 200)
            seen += self.ids(r)
            pages += 1
            cursor = r.json['next_cursor']
            if cursor is None:
                break
        self.assertEqual((seen, pages), (self.expected, 3))

    def test_two_clients_with_the_same_last_visit_are_not_lost_between_pages(self):
        day = at(-30)
        twins = [self.client_row(f'3461200000{i}') for i in range(3)]
        for i, cid in enumerate(twins):
            self.book(cid, day, name=f'Maria Gemela{i}', email=f'g{i}@example.com', tlf=f'61200000{i}', worker=self.eva if i != 1 else self.luis)
        seen, cursor = [], None
        for _ in range(10):
            r = self.search('gemela', limit=1, **({'cursor': cursor} if cursor else {}))
            seen += self.ids(r)
            cursor = r.json['next_cursor']
            if not cursor:
                break
        self.assertEqual(sorted(seen), sorted(twins))

    def test_the_last_page_has_no_cursor_and_the_default_limit_is_applied(self):
        r = self.search('maria')
        self.assertEqual((len(r.json['clients']), r.json['next_cursor']), (5, None))


class TestRoles(SearchCase):

    def setUp(self):
        super().setUp()
        self.shared = self.client_row('34600111222')
        self.book(self.shared, at(-9), name='Maria Compartida', email='con.eva@example.com', tlf='600111222', worker=self.eva)
        self.book(self.shared, at(-5), name='Maria Compartida', email='con.luis@example.com', tlf='600111222', worker=self.luis)
        self.book(self.shared, at(4), status='C', name='Maria Compartida', email='con.luis@example.com', tlf='600111222', worker=self.luis)
        self.only_luis = self.client_row('34677000000')
        self.book(self.only_luis, at(-3), name='Solo De Luis', email='solo.luis@example.com', tlf='677000000', worker=self.luis)

    def test_the_owner_sees_every_client_of_the_local(self):
        self.assertEqual(sorted(self.names(self.search('solo'))), ['Solo De Luis'])
        self.assertEqual(self.names(self.search('compartida')), ['Maria Compartida'])
        self.assertEqual(self.search('compartida').json['clients'][0]['visits'], 2)

    def test_a_worker_only_finds_clients_with_bookings_of_her_own(self):
        self.assertEqual(self.names(self.search('solo', headers=self.worker(self.eva))), [])
        self.assertEqual(self.names(self.search('solo.luis@', headers=self.worker(self.eva))), [])
        self.assertEqual(self.names(self.search('677000', headers=self.worker(self.eva))), [])
        self.assertEqual(self.names(self.search('solo', headers=self.worker(self.luis))), ['Solo De Luis'])

    def test_a_worker_sees_email_and_phone_but_only_from_her_own_bookings(self):
        eva = self.search('compartida', headers=self.worker(self.eva)).json['clients'][0]
        self.assertEqual((eva['email'], eva['phone'], eva['visits'], eva['next_booking']), ('con.eva@example.com', '600111222', 1, None))
        luis = self.search('compartida', headers=self.worker(self.luis)).json['clients'][0]
        self.assertEqual((luis['email'], luis['visits']), ('con.luis@example.com', 1))
        self.assertIsNotNone(luis['next_booking'])
        self.assertNotIn('con.luis', json.dumps(self.search('compartida', headers=self.worker(self.eva)).json))
        self.assertNotIn('con.eva', json.dumps(self.search('compartida', headers=self.worker(self.luis)).json))

    def test_a_worker_of_another_local_finds_nothing_here(self):
        other = self.worker(self.workers[B][0], B)
        self.assertEqual(self.names(self.search('maria', headers=other)), [])

    def test_a_worker_id_from_another_local_in_a_token_of_this_one_finds_nothing(self):
        stranger = self.worker(self.workers[B][0], A)  # peluquero de B con un token que dice ser del local A
        self.assertEqual(self.names(self.search('maria', headers=stranger)), [])

    def test_authentication(self):
        self.assertEqual(self.client.post(SEARCH, data=json.dumps({'q': 'maria'}), content_type='application/json').status_code, 401)
        self.assertEqual(self.client.post(SEARCH, headers={'Authorization': 'Bearer basura'}, data=json.dumps({'q': 'maria'}), content_type='application/json').status_code, 401)
        self.assertEqual(self.client.get(f'{SEARCH}?q=maria', headers=self.owner()).status_code, 405)  # el texto buscado no viaja en la URL: no hay GET
        self.assertEqual(self.client.get(f'{CLIENT}/{self.shared}').status_code, 401)


class TestDetail(SearchCase):

    def setUp(self):
        super().setUp()
        self.cid = self.client_row('34600111222')
        self.mine = [self.book(self.cid, at(-20 + i), worker=self.eva) for i in range(4)]
        self.theirs = self.book(self.cid, at(-8), worker=self.luis, email='luis@example.com')
        self.only_luis = self.client_row('34677000000')
        self.book(self.only_luis, at(-3), name='Solo De Luis', email='solo@example.com', worker=self.luis)

    def get(self, client_id, headers=None, **params):
        query = '&'.join(f'{k}={v}' for k, v in params.items())
        return self.client.get(f'{CLIENT}/{client_id}' + (f'?{query}' if query else ''), headers=headers or self.owner())

    def test_the_owner_sees_the_whole_history_newest_first_with_its_services(self):
        r = self.get(self.cid)
        self.assertEqual(r.status_code, 200, r.json)
        ids = [b['id'] for b in r.json['bookings']]
        self.assertEqual(ids, sorted(ids, key=lambda i: BookingModel.query.get(i).datetime_init, reverse=True))
        self.assertEqual(len(ids), 5)
        first = r.json['bookings'][0]
        self.assertEqual((first['services'][0]['name'], first['total_price'], first['status']), ('Corte', 15.0, 'D'))
        self.assertIn(first['worker']['name'], ('Eva', 'Luis'))
        self.assertEqual(r.json['client']['client_id'], self.cid)

    def test_a_worker_only_sees_her_own_bookings(self):
        r = self.get(self.cid, headers=self.worker(self.eva))
        self.assertEqual(sorted(b['id'] for b in r.json['bookings']), sorted(self.mine))
        self.assertNotIn('luis@example.com', json.dumps(r.json))

    def test_a_worker_cannot_open_a_client_without_bookings_of_her_own(self):
        self.assertEqual(self.get(self.only_luis, headers=self.worker(self.eva)).status_code, 403)

    def test_a_client_of_another_local_or_a_missing_one_is_404_for_everyone(self):
        other = self.client_row('34600999999', local_id=B)
        self.book(other, at(-3), local_id=B)
        for headers in (self.owner(), self.worker(self.eva)):
            self.assertEqual(self.get(other, headers=headers).status_code, 404)
            self.assertEqual(self.get(999999, headers=headers).status_code, 404)

    def test_the_owner_gets_404_for_a_client_with_no_bookings_left(self):
        empty = self.client_row('34688000000')
        self.assertEqual(self.get(empty).status_code, 404)

    def test_history_is_paginated(self):
        seen, cursor = [], None
        for _ in range(5):
            r = self.get(self.cid, limit=2, **({'cursor': cursor} if cursor else {}))
            seen += [b['id'] for b in r.json['bookings']]
            cursor = r.json['next_cursor']
            if not cursor:
                break
        self.assertEqual((len(seen), len(set(seen))), (5, 5))
        self.assertEqual(self.get(self.cid, cursor='!!!').status_code, 422)
        self.assertEqual(self.get(self.cid, limit=100).status_code, 422)


class TestBookingListContract(SearchCase):
    """`GET /booking/all` para el peluquero: ahora lleva correo y teléfono, pero solo de sus propias reservas."""

    def test_a_worker_gets_email_and_phone_of_her_own_bookings_and_never_of_another_worker(self):
        cid = self.client_row('34600111222')
        init = at(1)
        mine = self.book(cid, init, status='C', worker=self.eva, email='con.eva@example.com', tlf='600111222')
        theirs = self.book(self.client_row('34677000000'), init.replace(hour=12), status='C', worker=self.luis, email='con.luis@example.com', tlf='677000000')
        day = init.strftime('%Y-%m-%d')
        r = self.client.get(f'/api/v1/booking/all?date={day}', headers=self.worker(self.eva))
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual([b['id'] for b in r.json['bookings']], [mine])
        item = r.json['bookings'][0]
        self.assertEqual((item['client_email'], item['client_tlf']), ('con.eva@example.com', '600111222'))
        self.assertNotIn('con.luis', json.dumps(r.json))
        detail = self.client.get(f'/api/v1/booking/{mine}', headers=self.worker(self.eva))
        self.assertEqual((detail.json['client_email'], detail.json['client_tlf']), ('con.eva@example.com', '600111222'))
        self.assertEqual(self.client.get(f'/api/v1/booking/{theirs}', headers=self.worker(self.eva)).status_code, 403)


class TestLimitsAndLogs(SearchCase):

    def setUp(self):
        super().setUp()
        cid = self.client_row('34600111222')
        self.book(cid, at(-3), name='Maria Lopez', email='maria@example.com')

    def test_too_many_searches_in_a_minute_are_429_with_retry_after(self):
        with mock.patch.object(g, 'CLIENT_SEARCH_RATE_PER_MINUTE', 3):
            codes = [self.search('maria').status_code for _ in range(5)]
            blocked = self.search('maria')
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        self.assertTrue(int(blocked.headers['Retry-After']) >= 1)

    def test_the_limit_is_per_session(self):
        with mock.patch.object(g, 'CLIENT_SEARCH_RATE_PER_MINUTE', 1):
            self.assertEqual(self.search('maria').status_code, 200)
            self.assertEqual(self.search('maria').status_code, 429)
            self.assertEqual(self.search('maria', headers=self.worker(self.eva)).status_code, 200)  # otra sesión: su propio cupo
            self.assertEqual(self.search('maria', headers=self.owner(B)).status_code, 200)

    def test_if_the_limiter_cannot_reach_redis_the_search_still_works(self):
        with mock.patch('helpers.RateLimit.is_redis_test_mode', return_value=False), \
                mock.patch('helpers.RateLimit.create_redis_connection', side_effect=ConnectionError('down')):
            self.assertEqual(self.search('maria').status_code, 200)

    def test_the_responses_are_never_cached(self):
        self.assertEqual(self.search('maria').headers['Cache-Control'], 'no-store')
        self.assertEqual(self.client.get(f'{CLIENT}/{ClientModel.query.first().id}', headers=self.owner()).headers['Cache-Control'], 'no-store')
        self.assertEqual(self.search('x').headers['Cache-Control'], 'no-store')  # también los errores

    def test_a_database_error_does_not_carry_the_search_text_to_the_logs(self):
        from sqlalchemy.exc import OperationalError
        error = OperationalError('SELECT ... WHERE client_name LIKE ?', ('Zzyzx%',), Exception('deadlock'))
        with capture_logs() as logs, mock.patch.object(ClientSearch, 'search', side_effect=error):
            r = self.search('Zzyzx%20Qwerty')
            raw, failed = logs.raw(), logs.entries(event='client.search_failed')
        self.assertEqual(r.status_code, 500)
        self.assertNotIn('Zzyzx', raw)
        self.assertNotIn('Zzyzx', json.dumps(r.json))
        self.assertEqual([(e['data']['what'], e['data']['error_type']) for e in failed], [('search', 'OperationalError')])
        self.assertEqual(logs.entries(event='http.error'), [])  # no hay traceback con los parámetros

    def test_the_search_log_says_who_searched_without_the_text(self):
        with capture_logs() as logs:
            self.search('maria', headers=self.worker(self.eva))
            found = logs.entries(event='client.searched')
        self.assertEqual((found[0]['data']['role'], found[0]['data']['worker_id']), (g.WORKER_ROLE, self.eva))

    def test_the_search_text_never_reaches_the_logs(self):
        secrets = ('secretoquery@dominio.com', 'Zzyzx Qwerty', '655443322', 'Maria')
        with capture_logs() as logs:
            for q in ('secretoquery@dominio.com', 'Zzyzx%20Qwerty', '655443322', 'Maria', 'zz'):
                self.search(q)
            self.search('Maria', cursor='e30')
            raw, found = logs.raw(), logs.entries(event='client.searched')
        for secret in secrets:
            self.assertNotIn(secret, raw)
        self.assertNotIn('secretoquery', raw)
        self.assertEqual(sorted(e['data']['field'] for e in found), ['email', 'name', 'name', 'phone'])  # las dos rechazadas con 422 no dejan evento de búsqueda
        self.assertTrue(all({'role', 'query_length', 'results', 'more'} <= set(e['data']) and 'duration_ms' in e for e in found), found)
        self.assertTrue(all(e['data']['role'] == g.LOCAL_ROLE for e in found))

    def test_the_log_of_a_view_carries_the_client_id_and_no_personal_data(self):
        with capture_logs() as logs:
            self.client.get(f'{CLIENT}/{ClientModel.query.first().id}', headers=self.owner())
            raw, viewed = logs.raw(), logs.entries(event='client.viewed')
        self.assertEqual(len(viewed), 1)
        for secret in ('maria@example.com', 'Maria Lopez', '600111222'):
            self.assertNotIn(secret, raw)


class TestParsing(SearchCase):

    def test_classification(self):
        from helpers.ClientSearch import parse_query
        self.assertEqual(parse_query('maria@ex').kind, 'email')
        self.assertEqual((parse_query('+34 600-111').kind, parse_query('+34 600-111').digits), ('phone', '34600111'))
        self.assertEqual(parse_query('Maria  Lopez').tokens, ('Maria', 'Lopez'))
        self.assertEqual(len(parse_query('a b c d e f g h').tokens), 5)  # tope de palabras
        with self.assertRaises(ValueError):
            parse_query('+1 2')

    def test_cursor_round_trip_and_rejects_garbage(self):
        when = datetime.datetime(2030, 1, 2, 3, 4)
        self.assertEqual(ClientSearch.decode_cursor(ClientSearch.encode_cursor(when, 7)), (when, 7))
        for bad in ('x', 'e30', 'WyJub3QtYS1kYXRlIiwgMV0', 'WzEsIDJd', 'WyIyMDMwLTAxLTAyIiwgdHJ1ZV0'):
            with self.subTest(bad=bad), self.assertRaises(ClientSearch.InvalidCursor):
                ClientSearch.decode_cursor(bad)


class TestBenchScript(SearchCase):
    """`scripts/client_search_bench.py` (solo lectura): se carga como en `test_reminder_review.py` y se ejecuta sobre la BD de pruebas."""

    def load(self):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parents[2] / 'scripts' / 'client_search_bench.py'
        spec = importlib.util.spec_from_file_location('client_search_bench_script', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_it_measures_and_shows_the_plan_without_writing_anything(self):
        script = self.load()
        cid = self.client_row('34600111222')
        self.book(cid, at(-3))
        before = BookingModel.query.count(), ClientModel.query.count()
        out = script.run(script.parse_args(['--local', A, '--queries', 'maria,600111', '--runs', '3']))
        self.assertIn('"maria" (name): 1 resultados', out)
        self.assertIn('"600111" (phone): 1 resultados', out)
        self.assertIn('ix_booking_worker_search', out)  # el plan usa el índice cubriente
        self.assertIn('Presupuesto p95 < 100 ms: CUMPLIDO', out)
        self.assertEqual((BookingModel.query.count(), ClientModel.query.count()), before)

    def test_percentile(self):
        script = self.load()
        self.assertEqual(script.percentile95([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]), 10)
        self.assertEqual(script.percentile95([5]), 5)
