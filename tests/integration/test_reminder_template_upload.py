"""Plantilla del recordatorio subida como lo documenta `docs/email-system.md` (F1.11): la plantilla de ejemplo del repo se sube con
`POST /api/v1/files/pages` por la API real y el correo que sale de `send_reminder_task` la usa de verdad. Solo se sustituye el SMTP.

Cubre lo que no ve el test unitario del render: la subida por el endpoint, la lectura del fichero del local, que el enlace de cancelar
lleve un token que funciona y que el de cambiar solo salga con `update_link` y nunca sea la URL de cancelar."""
import datetime
import io
import json
import re
from pathlib import Path
from unittest import mock

from flask_testing import TestCase

from app import create_app, db
from celery_app.tasks import send_reminder_task
from globals import PARAM_FILE_NAME
from helpers import ReminderClaim as rcl
from helpers import ReminderConfig as cfg
from models.booking import BookingModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.local_settings import LocalSettingsModel
from tests.config_test import config_test, getUrl, setParams
from tests.configure_local_base import configure

EXAMPLE = Path(__file__).resolve().parents[2] / 'docs' / 'templates' / 'email_reminder.example.html'
CANCEL = 'https://www.local.com/cancel/{booking_token}'
UPDATE = 'https://www.local.com/update/{booking_token}'
UNSUBSCRIBE = 'https://www.local.com/baja/{booking_token}'


class TestUploadedReminderTemplate(TestCase):

    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        self.sent = []

        def fake_smtp(smtp_mail, smtp_user, smtp_passwd, smtp_host, smtp_port, to, subject, domain, content, type, name=None, _uuid=None):
            self.sent.append((to, subject, content))
            return True

        for patcher in (mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 0),
                        mock.patch('helpers.EmailController.send_mail', side_effect=fake_smtp)):
            patcher.start()
            self.addCleanup(patcher.stop)
        cfg.invalidate_cache()
        self.addCleanup(cfg.invalidate_cache)

        db.create_all()
        config_test.config(db=db)
        self.local = configure(self.client, config_test.ADMIN_TOKEN, self.assertEqual, -1, set_local_settings=True, set_smtp_settings=True)
        self.locals = self.local.locals
        self.local_id = self.local.local['id']
        self.set_links(cancel_link=CANCEL, update_link=UPDATE)
        now = datetime.datetime.utcnow()
        db.session.add(LocalReminderSettingsModel(local_id=self.local_id, enabled=True, rollout_mode='all', unsubscribe_link=UNSUBSCRIBE,
                                                  datetime_created=now, datetime_updated=now))
        db.session.commit()
        self.upload_example()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def set_links(self, **links):
        LocalSettingsModel.query.filter_by(local_id=self.local_id).update(links)
        db.session.commit()

    def upload_example(self, content=None):
        data = {PARAM_FILE_NAME: (io.BytesIO(content if content is not None else EXAMPLE.read_bytes()), 'email_reminder.html')}
        r = self.client.post(getUrl('files', 'pages'), data=data, headers={'Authorization': f'Bearer {self.local.refresh_token}'},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 201, r.json)

    def send(self):
        """Crea la reserva y su recordatorio, ejecuta la tarea y devuelve `(token de la reserva, asunto, cuerpo)` del correo."""
        opening = self.local.timetable[0]['opening_time']
        day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
        data = {'client_name': 'Client Test', 'client_tlf': '600000000', 'client_email': 'client@example.com',
                'datetime_init': f'{day} {opening}', 'services_ids': [self.local.services[0]['id']], 'reminder_opt_in': True}
        r = self.client.post(getUrl('booking', 'local', self.local_id), data=json.dumps(data), content_type='application/json')
        self.assertEqual(r.status_code, 201, r.json)
        booking = db.session.get(BookingModel, r.json['booking']['id'])
        reminder = rcl.create_reminder(booking.id, booking.datetime_init, 'email', datetime.datetime.utcnow() - datetime.timedelta(minutes=1))
        self.sent.clear()  # descarta el correo de confirmación de la reserva

        self.assertEqual(send_reminder_task.apply(args=(reminder.id,)).get(), 'sent')

        self.assertEqual(len(self.sent), 1)
        _to, subject, body = self.sent[0]
        return booking.id, subject, body

    def test_the_uploaded_example_is_rendered_into_the_mail_with_every_marker_replaced(self):
        _, subject, body = self.send()

        self.assertEqual(subject, f'Recordatorio de tu cita en {self.local.local["name"]}')
        self.assertEqual(re.findall(r'\{[a-z_\-]+\}', body), [])
        self.assertIn('Hola Client Test', body)
        self.assertNotIn('href=""', body)

    def test_the_cancel_link_carries_a_working_token_and_the_update_link_is_its_own_url(self):
        booking_id, _, body = self.send()

        token = re.search(r'https://www\.local\.com/cancel/([\w\-\.]+)"', body).group(1)
        r = self.client.get(setParams(getUrl('booking'), session=token), content_type='application/json')
        self.assertEqual((r.status_code, r.json.get('id')), (200, booking_id))
        self.assertIn(f'href="https://www.local.com/update/{token}"', body)
        self.assertEqual(body.count('https://www.local.com/cancel/'), 1)
        self.assertIn(f'href="https://www.local.com/baja/{token}"', body)

    def test_without_an_update_link_the_change_button_is_removed_not_left_blank(self):
        self.set_links(update_link=None)

        _, _, body = self.send()

        self.assertNotIn('Ver o modificar', body)
        self.assertNotIn('/update/', body)
        self.assertNotIn('href=""', body)
        self.assertIn('Cancelar reserva', body)

    def test_uploading_again_replaces_the_template(self):
        self.upload_example(EXAMPLE.read_bytes().replace(b'Cancelar reserva', b'Anular mi cita'))

        _, _, body = self.send()

        self.assertIn('Anular mi cita', body)
        self.assertNotIn('Cancelar reserva', body)

    def test_a_missing_cancel_link_still_sends_but_leaves_a_warning_in_the_log(self):
        self.set_links(cancel_link=None)

        with mock.patch('helpers.EmailController.log') as log:
            self.send()

        warnings = [c.args[0] for c in log.call_args_list if c.kwargs.get('level') == 'WARNING' and "'cancel_link'" in c.args[0]]
        self.assertEqual(len(warnings), 1)
