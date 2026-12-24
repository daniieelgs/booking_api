"""Ficheros públicos entre dos servidores que comparten la base de datos (#319).

El servidor A es la carpeta pública normal de los tests; el B, otra carpeta y otra `FILE_SYNC_SELF_URL`. La red se sustituye por una petición
real al mismo cliente de Flask haciendo de servidor A.
"""
import hashlib
import io
import os
import shutil
import tempfile
from contextlib import contextmanager
from unittest import mock
from urllib.parse import urlsplit

import requests
from flask_testing import TestCase

import globals as g
from app import create_app, db
from globals import IMAGE_TYPE_LOGOS, PARAM_FILE_NAME
from helpers import FileSync
from models.file import FileModel
from tests.config_test import config_test, getUrl
from tests.configure_local_base import LocalBase

PNG = b'\x89PNG\r\n\x1a\n-fake-image-bytes'
LOGO = 'images/logos/logo.png'
PAGE = 'pages/email_confirmed.html'
URL_A = 'https://server-a.test'
URL_B = 'https://server-b.test'


class TestFileSync(TestCase):

    def create_app(self):
        app = create_app(config_test)
        self.locals = []
        return app

    def setUp(self):
        db.create_all()
        config_test.config(db=db)
        base = LocalBase(self.client, config_test.ADMIN_TOKEN, self.assertEqual)
        base.create_local(-1, set_local_settings=False, set_smtp_settings=False)
        self.locals.extend(base.locals)
        self.local = base
        self.local_id = base.local['id']

        self.folder_a = os.environ['PUBLIC_FOLDER']
        self.server_b = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.server_b, ignore_errors=True)
        self.folder_b = os.path.join(self.server_b, 'public')
        os.makedirs(self.folder_b)
        self.patch(mock.patch.dict(os.environ, {'FILE_SYNC_FOLDER': os.path.join(self.server_b, 'work')}))
        self.patch(mock.patch.object(g, 'FILE_SYNC_SELF_URL', URL_A))
        self.patch(mock.patch.object(g, 'FILE_SYNC_ENABLED', True))
        self.patch(mock.patch.object(g, 'STAGING_MODE', False))
        FileSync._recent_failures.clear()
        self.origin_requests = []

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        config_test.drop(self.locals)

    def patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- utilidades ---

    def bearer(self, token=None):
        return {'Authorization': f'Bearer {token or self.local.refresh_token}'}

    def upload(self, kind='logos', filename='logo.png', content=PNG):
        return self.client.post(getUrl('files', kind), data={PARAM_FILE_NAME: (io.BytesIO(content), filename)}, headers=self.bearer(),
                                content_type='multipart/form-data')

    def row(self, path=LOGO):
        db.session.expire_all()
        return FileModel.query.filter_by(local_id=self.local_id, path=path).first()

    def disk(self, folder, path=LOGO):
        return os.path.join(os.getcwd(), folder, self.local_id, *path.split('/'))

    def public_url(self, path=LOGO):
        public = os.environ['PUBLIC_FOLDER_URL']
        if path == PAGE:
            return f'/{public}/pages/local/{self.local_id}/email_confirmed.html'
        return f'/{public}/images/local/{self.local_id}/{IMAGE_TYPE_LOGOS}/logo.png'

    def fake_get(self, url, headers=None, **options):
        """El servidor A atendiendo la petición del B."""
        self.origin_requests.append((url, headers))
        with mock.patch.dict(os.environ, {'PUBLIC_FOLDER': self.folder_a}), mock.patch.object(g, 'FILE_SYNC_SELF_URL', URL_A):
            r = self.client.get(urlsplit(url).path, headers=headers)
        response = mock.MagicMock(status_code=r.status_code)
        response.__enter__.return_value = response
        response.iter_content.return_value = [r.data]
        return response

    @contextmanager
    def on_server_b(self, get=None):
        with mock.patch.dict(os.environ, {'PUBLIC_FOLDER': self.folder_b}), mock.patch.object(g, 'FILE_SYNC_SELF_URL', URL_B), \
                mock.patch.object(FileSync.requests, 'get', side_effect=get or self.fake_get):
            yield

    # --- subida y borrado ---

    def test_upload_records_hash_and_origin(self):
        self.assertEqual(self.upload().status_code, 201)

        row = self.row()
        self.assertEqual(row.sha256, hashlib.sha256(PNG).hexdigest())
        self.assertEqual(row.source_url, URL_A)

    def test_upload_without_self_url_records_no_origin(self):
        with mock.patch.object(g, 'FILE_SYNC_SELF_URL', ''):
            self.upload()

        self.assertIsNone(self.row().source_url)
        self.assertIsNotNone(self.row().sha256)

    def test_replacing_a_page_updates_hash_and_origin(self):
        self.upload('pages', 'email_confirmed.html', b'<html>v1</html>')

        with self.on_server_b():
            self.assertEqual(self.upload('pages', 'email_confirmed.html', b'<html>v2</html>').status_code, 201)

        row = self.row(PAGE)
        self.assertEqual(row.sha256, hashlib.sha256(b'<html>v2</html>').hexdigest())
        self.assertEqual(row.source_url, URL_B)

    def test_uploading_on_the_other_server_an_existing_image_is_409_and_writes_nothing(self):
        self.upload()

        with self.on_server_b():
            r = self.upload()

        self.assertEqual(r.status_code, 409)
        self.assertFalse(os.path.exists(self.disk(self.folder_b)))

    def test_a_leftover_file_without_row_does_not_block_the_upload(self):
        os.makedirs(os.path.dirname(self.disk(self.folder_b)))
        with open(self.disk(self.folder_b), 'wb') as handle:
            handle.write(b'leftover')

        with self.on_server_b():
            r = self.upload()

        self.assertEqual(r.status_code, 201)
        with open(self.disk(self.folder_b), 'rb') as handle:
            self.assertEqual(handle.read(), PNG)

    def test_delete_on_a_server_without_the_file(self):
        self.upload()

        with self.on_server_b():
            r = self.client.delete(getUrl('files', 'logos', 'logo.png'), headers=self.bearer())

        self.assertEqual(r.status_code, 204)
        self.assertIsNone(self.row())

    # --- descarga al vuelo ---

    def test_a_missing_file_is_downloaded_saved_and_served(self):
        self.upload()

        with self.on_server_b():
            first = self.client.get(self.public_url())
            second = self.client.get(self.public_url())

        self.assertEqual((first.status_code, first.data), (200, PNG))
        self.assertEqual((second.status_code, second.data), (200, PNG))
        self.assertEqual(len(self.origin_requests), 1)
        self.assertEqual(self.origin_requests[0][1], {FileSync.SYNC_HEADER: '1'})
        with open(self.disk(self.folder_b), 'rb') as handle:
            self.assertEqual(handle.read(), PNG)

    def test_origin_down_is_500_and_not_retried_at_once(self):
        self.upload()
        get = mock.Mock(side_effect=requests.ConnectionError('down'))

        with self.on_server_b(get=get):
            first = self.client.get(self.public_url())
            second = self.client.get(self.public_url())

        self.assertEqual((first.status_code, second.status_code), (500, 500))
        self.assertEqual(get.call_count, 1)

    def test_wrong_content_at_the_origin_is_500_and_is_not_saved(self):
        self.upload()
        with open(self.disk(self.folder_a), 'wb') as handle:
            handle.write(b'tampered')

        with self.on_server_b():
            r = self.client.get(self.public_url())

        self.assertEqual(r.status_code, 500)
        self.assertFalse(os.path.exists(self.disk(self.folder_b)))

    def test_a_server_never_downloads_to_answer_another_server(self):
        self.upload()

        with self.on_server_b():
            r = self.client.get(self.public_url(), headers={FileSync.SYNC_HEADER: '1'})

        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.origin_requests, [])

    def test_disabled_keeps_the_404(self):
        self.upload()

        with self.on_server_b(), mock.patch.object(g, 'FILE_SYNC_ENABLED', False):
            r = self.client.get(self.public_url())

        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.origin_requests, [])

    def test_missing_on_its_own_origin_is_404(self):
        self.upload()
        os.remove(self.disk(self.folder_a))

        r = self.client.get(self.public_url())

        self.assertEqual(r.status_code, 404)

    def test_a_deleted_file_is_not_served_even_if_it_is_still_on_disk(self):
        self.upload()
        with self.on_server_b():
            self.client.get(self.public_url())
        self.client.delete(getUrl('files', 'logos', 'logo.png'), headers=self.bearer())

        with self.on_server_b():
            r = self.client.get(self.public_url())

        self.assertEqual(r.status_code, 404)

    def test_privacy_templates_are_downloaded_too(self):
        from helpers.Privacy import KIND_ACCESS
        from helpers.PrivacyDelivery import load_local_page
        self.upload('pages', 'email_privacy_access.html', b'<html>{link}</html>')

        with self.on_server_b():
            template = load_local_page(self.local_id, KIND_ACCESS)

        self.assertEqual(template, '<html>{link}</html>')

    def test_email_templates_are_downloaded_too(self):
        from resources.public_files import generateFileResponse
        self.upload('pages', 'email_confirmed.html', b'<html>template</html>')

        with self.on_server_b():
            response = generateFileResponse(self.local_id, PAGE)

        self.assertEqual(response.get_data(), b'<html>template</html>')

    # --- sincronización y carga inicial ---

    def test_sync_updates_and_removes_on_the_other_server(self):
        self.upload('pages', 'email_confirmed.html', b'<html>v1</html>')
        self.upload()
        with self.on_server_b():
            first = FileSync.run_sync()
        self.upload('pages', 'email_confirmed.html', b'<html>v2</html>')
        self.client.delete(getUrl('files', 'logos', 'logo.png'), headers=self.bearer())
        for path in (PAGE, LOGO):
            os.utime(self.disk(self.folder_b, path), (0, 0))

        with self.on_server_b():
            second = FileSync.run_sync()

        self.assertEqual(sorted(first.downloaded), sorted([f'{self.local_id}/{LOGO}', f'{self.local_id}/{PAGE}']))
        self.assertEqual(second.updated, [f'{self.local_id}/{PAGE}'])
        self.assertEqual(second.removed, [f'{self.local_id}/{LOGO}'])
        self.assertFalse(os.path.exists(self.disk(self.folder_b)))
        with open(self.disk(self.folder_b, PAGE), 'rb') as handle:
            self.assertEqual(handle.read(), b'<html>v2</html>')

    def test_register_records_the_existing_files(self):
        self.upload()
        db.session.query(FileModel).update({'sha256': None, 'source_url': None})
        db.session.commit()

        dry = FileSync.register_existing(dry_run=True)
        self.assertEqual(dry.registered, [f'{self.local_id}/{LOGO}'])
        self.assertIsNone(self.row().sha256)

        report = FileSync.register_existing()

        self.assertEqual(report.registered, [f'{self.local_id}/{LOGO}'])
        self.assertEqual((self.row().sha256, self.row().source_url), (hashlib.sha256(PNG).hexdigest(), URL_A))

    def test_register_needs_the_self_url_and_reports_missing_files(self):
        self.upload()
        db.session.query(FileModel).update({'sha256': None, 'source_url': None})
        db.session.commit()

        with mock.patch.object(g, 'FILE_SYNC_SELF_URL', ''):
            self.assertEqual(FileSync.register_existing().note, 'self_url_not_configured')
        os.remove(self.disk(self.folder_a))
        report = FileSync.register_existing()

        self.assertEqual(report.failed, [{'file': f'{self.local_id}/{LOGO}', 'reason': 'missing_locally'}])
        self.assertIsNone(self.row().sha256)

    # --- disparadores ---

    def test_admin_can_run_a_dry_run(self):
        self.upload()

        with self.on_server_b():
            r = self.client.post(getUrl('admin', 'files', 'sync') + '?dry_run=true', headers=self.bearer(config_test.ADMIN_TOKEN))

        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json['dry_run'])
        self.assertEqual(r.json['downloaded'], [f'{self.local_id}/{LOGO}'])
        self.assertFalse(os.path.exists(self.disk(self.folder_b)))

    def test_admin_can_run_the_sync(self):
        self.upload()

        with self.on_server_b():
            r = self.client.post(getUrl('admin', 'files', 'sync'), headers=self.bearer(config_test.ADMIN_TOKEN))

        self.assertEqual((r.status_code, r.json['status']), (200, 'done'))
        self.assertTrue(os.path.exists(self.disk(self.folder_b)))

    def test_admin_endpoint_rejects_anonymous_and_local_tokens(self):
        url = getUrl('admin', 'files', 'sync')

        self.assertEqual(self.client.post(url).status_code, 401)
        self.assertEqual(self.client.post(url, headers=self.bearer('not-a-token')).status_code, 401)
        self.assertEqual(self.client.post(url, headers=self.bearer()).status_code, 403)

    def test_daily_task_does_nothing_while_disabled(self):
        from celery_app.tasks import sync_public_files

        with mock.patch.object(g, 'FILE_SYNC_ENABLED', False), mock.patch.object(FileSync, 'run_sync') as run:
            self.assertFalse(sync_public_files())

        run.assert_not_called()

    def test_daily_task_runs_the_sync(self):
        from celery_app.tasks import sync_public_files
        self.upload()

        with self.on_server_b():
            self.assertTrue(sync_public_files())

        self.assertTrue(os.path.exists(self.disk(self.folder_b)))
