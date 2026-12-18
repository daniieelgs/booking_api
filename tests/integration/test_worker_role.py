import json

from flask_testing import TestCase

from app import create_app, db
from globals import LOCAL_ROLE, WORKER_ROLE
from models.user_session import UserSessionModel
from tests.config_test import config_test, getUrl
from tests.configure_local_base import configure

WORKER_EMAIL = 'peluquero@test.com'
WORKER_PASSWORD = 'clave-del-peluquero-1'


class TestWorkerRole(TestCase):
    """#295: el login dice el rol de la sesión y el peluquero (`W`) no puede gestionar el salón (servicios, peluqueros, grupos, horario, local y ficheros)."""

    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        self.base = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual)
        self.locals.extend(self.base.locals)
        if UserSessionModel.query.filter_by(user=WORKER_ROLE).first() is None:
            db.session.add(UserSessionModel(user=WORKER_ROLE, name='Worker'))
            db.session.commit()
        self.owner = self.bearer(self.base.refresh_token)
        self.owner_fresh = self.bearer(self.base.access_token)
        # un peluquero con correo y contraseña, para iniciar sesión como tal
        worker = {'name': 'Peluquero', 'last_name': 'Con Acceso', 'email': WORKER_EMAIL, 'password': WORKER_PASSWORD, 'work_groups': [self.base.work_groups[0]['id']]}
        r = self.client.post(getUrl('worker'), headers=self.owner, data=json.dumps(worker), content_type='application/json')
        self.assertEqual(r.status_code, 201)
        self.worker_id = r.json['id']
        login = self.login(WORKER_EMAIL, WORKER_PASSWORD)
        self.assertEqual(login.status_code, 200)
        self.worker = self.bearer(login.json['refresh_token'])
        self.worker_fresh = self.bearer(login.json['access_token'])

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    @staticmethod
    def bearer(token):
        return {'Authorization': f'Bearer {token}'}

    def login(self, email, password):
        return self.client.post(getUrl('local', 'login'), data=json.dumps({'email': email, 'password': password}), content_type='application/json')

    def send(self, method, url, headers, body=None):
        return getattr(self.client, method)(url, headers=headers, data=json.dumps(body) if body is not None else None, content_type='application/json')

    # --- rol en la respuesta del login ---

    def test_worker_login_returns_role_w_and_worker_id(self):
        r = self.login(WORKER_EMAIL, WORKER_PASSWORD)

        self.assertEqual(r.json['role'], WORKER_ROLE)
        self.assertEqual(r.json['worker_id'], self.worker_id)

    def test_owner_login_returns_role_l_and_null_worker_id(self):
        email = self.base.local['email']
        from passlib.hash import pbkdf2_sha256
        from models.local import LocalModel
        local = LocalModel.query.get(self.base.local['id'])
        local.password = pbkdf2_sha256.hash('clave-de-la-duena-1')
        db.session.commit()

        r = self.login(email, 'clave-de-la-duena-1')

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json['role'], LOCAL_ROLE)
        self.assertIsNone(r.json['worker_id'])

    # --- el peluquero no puede gestionar el salón ---

    def forbidden_calls(self):
        """(método, url, cuerpo, tipo de token) de cada acción de gestión; con el token de peluquero todas deben dar 403."""
        service_id = self.base.work_groups[0]['services'][0]['id']
        wg_id = self.base.work_groups[0]['id']
        return [
            ('post', getUrl('service'), {'name': 'Corte nuevo', 'duration': 30, 'price': 10, 'work_group': wg_id}, 'refresh'),
            ('put', getUrl('service', service_id), {'name': 'Corte editado', 'duration': 30, 'price': 10, 'work_group': wg_id}, 'refresh'),
            ('delete', getUrl('service', service_id), None, 'fresh'),
            ('post', getUrl('worker'), {'name': 'Otro', 'last_name': 'Peluquero', 'work_groups': [wg_id]}, 'refresh'),
            ('put', getUrl('worker', self.worker_id), {'name': 'Cambiado', 'last_name': 'Peluquero', 'work_groups': [wg_id]}, 'refresh'),
            ('delete', getUrl('worker', self.worker_id), None, 'fresh'),
            ('post', getUrl('work_group'), {'name': 'Grupo nuevo'}, 'refresh'),
            ('put', getUrl('work_group', wg_id), {'name': 'Grupo editado'}, 'refresh'),
            ('delete', getUrl('work_group', wg_id), None, 'fresh'),
            ('put', getUrl('timetable'), [{'opening_time': '10:00:00', 'closing_time': '15:00:00', 'weekday_short': 'mo'}], 'refresh'),
            ('patch', getUrl('local'), {'name': 'Nombre nuevo'}, 'fresh'),
        ]

    def worker_token(self, kind):
        return self.worker_fresh if kind == 'fresh' else self.worker

    def test_worker_cannot_manage_the_salon(self):
        for method, url, body, kind in self.forbidden_calls():
            with self.subTest(method=method, url=url):
                r = self.send(method, url, self.worker_token(kind), body)
                self.assertEqual(r.status_code, 403, r.data)

    def test_forbidden_calls_change_nothing(self):
        for method, url, body, kind in self.forbidden_calls():
            self.send(method, url, self.worker_token(kind), body)

        workers = self.client.get(getUrl('worker'), headers=self.owner).json
        self.assertIn(self.worker_id, [w['id'] for w in workers['workers']])
        self.assertEqual(len(workers['workers']), 4)

    def test_worker_can_still_read_what_the_agenda_needs(self):
        local_id = self.base.local['id']
        for url in (getUrl('worker'), getUrl('service', 'local', local_id), getUrl('timetable', 'local', local_id, 'week')):
            with self.subTest(url=url):
                r = self.client.get(url, headers=self.worker)
                self.assertEqual(r.status_code, 200)

    # --- la dueña sigue pudiendo ---

    def test_owner_can_still_manage_the_salon(self):
        wg_id = self.base.work_groups[0]['id']
        r = self.send('post', getUrl('service'), self.owner, {'name': 'Corte nuevo', 'duration': 30, 'price': 10, 'work_group': wg_id})
        self.assertEqual(r.status_code, 201, r.data)
        service_id = r.json['id']

        r = self.send('put', getUrl('service', service_id), self.owner, {'name': 'Corte editado', 'duration': 30, 'price': 12, 'work_group': wg_id})
        self.assertEqual(r.status_code, 200, r.data)

        r = self.send('post', getUrl('worker'), self.owner, {'name': 'Nuevo', 'last_name': 'Peluquero', 'work_groups': [wg_id]})
        self.assertEqual(r.status_code, 201, r.data)

        r = self.send('patch', getUrl('local'), self.owner_fresh, {'name': 'Nombre nuevo'})
        self.assertEqual(r.status_code, 200, r.data)

    def test_without_token_is_still_401(self):
        r = self.send('delete', getUrl('service', 1), {})

        self.assertEqual(r.status_code, 401)
