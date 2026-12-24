"""Sincronización de ficheros públicos (#319): descarga verificada y protecciones de `run_sync`, sin base de datos ni red."""
import hashlib
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import requests
from sqlalchemy.exc import SQLAlchemyError

import globals as g
from helpers import FileSync
from helpers.error.FileSyncError.FileDownloadException import FileDownloadException

LOCAL = 'a' * 32
ORIGIN = 'https://server-a.test'
SELF = 'https://server-b.test'
LOGO = 'images/logos/logo.png'
PAGE = 'pages/email_confirmed.html'
NEW = b'new-content'
OLD = b'old-content'


def digest(content):
    return hashlib.sha256(content).hexdigest()


def record(path=LOGO, content=NEW, source=ORIGIN):
    return FileSync.FileRecord(LOCAL, path, None if content is None else digest(content), source)


class FakeResponse:
    def __init__(self, status=200, content=NEW):
        self.status_code = status
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, size):
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]


class Base(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.public = os.path.join(self.root, 'public')
        self.work = os.path.join(self.root, 'work')
        os.makedirs(self.public)
        for patcher in (mock.patch.dict(os.environ, {'PUBLIC_FOLDER': self.public, 'PUBLIC_FOLDER_URL': 'public', 'FILE_SYNC_FOLDER': self.work}),
                        mock.patch.object(g, 'FILE_SYNC_SELF_URL', SELF), mock.patch.object(g, 'STAGING_MODE', False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def path(self, path, local_id=LOCAL):
        return os.path.join(self.public, local_id, *path.split('/'))

    def put(self, path, content, age=3600, local_id=LOCAL):
        target = self.path(path, local_id)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, 'wb') as handle:
            handle.write(content)
        then = time.time() - age
        os.utime(target, (then, then))
        return target

    def read(self, path):
        with open(self.path(path), 'rb') as handle:
            return handle.read()

    def trashed(self):
        found = {}
        trash = os.path.join(self.work, 'trash')
        for folder, _, names in os.walk(trash):
            for name in names:
                relative = os.path.relpath(os.path.join(folder, name), trash).replace('\\', '/')
                with open(os.path.join(folder, name), 'rb') as handle:
                    found[relative.split('/', 1)[1]] = handle.read()
        return found

    def sync(self, records, response=None, dry_run=False):
        self.get = mock.Mock(side_effect=response) if callable(response) or isinstance(response, Exception) else mock.Mock(return_value=response or FakeResponse())
        with mock.patch.object(FileSync, '_read_records', return_value=records), mock.patch.object(FileSync.requests, 'get', self.get):
            return FileSync.run_sync(dry_run=dry_run)


class TestDownload(Base):

    def fetch(self, response):
        with mock.patch.object(FileSync.requests, 'get', side_effect=response if isinstance(response, Exception) else None,
                               return_value=response) as get:
            self.get = get
            return FileSync.download(record())

    def assert_fails(self, reason, response):
        with self.assertRaises(FileDownloadException) as raised:
            self.fetch(response)
        self.assertEqual(raised.exception.reason, reason)

    def test_returns_the_verified_content(self):
        self.assertEqual(self.fetch(FakeResponse()), NEW)

    def test_asks_the_origin_without_following_redirects_and_marks_the_request(self):
        self.fetch(FakeResponse())

        url = self.get.call_args.args[0]
        options = self.get.call_args.kwargs
        self.assertEqual(url, f'{ORIGIN}/public/images/local/{LOCAL}/logos/logo.png')
        self.assertEqual(options['headers'], {FileSync.SYNC_HEADER: '1'})
        self.assertEqual(options['timeout'], (3, 10))
        self.assertFalse(options['allow_redirects'])

    def test_url_of_a_page_quotes_the_name(self):
        self.assertEqual(FileSync.download_url(record('pages/a b.html')), f'{ORIGIN}/public/pages/local/{LOCAL}/a%20b.html')

    def test_hash_mismatch(self):
        self.assert_fails('hash_mismatch', FakeResponse(content=OLD))

    def test_error_status(self):
        self.assert_fails('http_404', FakeResponse(status=404))

    def test_redirect_is_an_error(self):
        self.assert_fails('http_302', FakeResponse(status=302))

    def test_origin_down(self):
        self.assert_fails('unreachable', requests.ConnectionError('down'))

    def test_too_large(self):
        with mock.patch.object(FileSync, 'MAX_DOWNLOAD_BYTES', 3):
            self.assert_fails('too_large', FakeResponse())


class TestRules(Base):

    def test_only_the_three_public_folders_are_managed(self):
        for path in (LOGO, 'images/gallery/a.jpg', PAGE):
            self.assertTrue(FileSync.is_managed_path(LOCAL, path), path)
        for path in ('images/a.png', 'other/a.png', 'pages/../a.html', 'images/logos/../../a', 'pages/.env', 'pages/', 'pages/a\\b.html'):
            self.assertFalse(FileSync.is_managed_path(LOCAL, path), path)
        self.assertFalse(FileSync.is_managed_path('..', PAGE))

    def test_nothing_is_downloaded_without_hash_or_origin_or_from_itself(self):
        self.assertTrue(FileSync.can_download(record()))
        self.assertFalse(FileSync.can_download(record(content=None)))
        self.assertFalse(FileSync.can_download(record(source=None)))
        self.assertFalse(FileSync.can_download(record(source=SELF + '/')))

    def test_self_url_must_be_http(self):
        for value, expected in ((SELF + '/', SELF), ('', None), ('server-b.test', None), ('ftp://x', None), ('https://' + 'a' * 200, None)):
            with mock.patch.object(g, 'FILE_SYNC_SELF_URL', value):
                self.assertEqual(FileSync.self_url(), expected)


class TestRunSync(Base):

    def test_downloads_what_is_missing(self):
        report = self.sync([record()])

        self.assertEqual(report.downloaded, [f'{LOCAL}/{LOGO}'])
        self.assertEqual(self.read(LOGO), NEW)
        self.assertEqual(report.status, 'done')

    def test_replaces_what_changed_and_keeps_a_copy(self):
        self.put(PAGE, OLD)

        report = self.sync([record(PAGE)])

        self.assertEqual(report.updated, [f'{LOCAL}/{PAGE}'])
        self.assertEqual(self.read(PAGE), NEW)
        self.assertEqual(self.trashed(), {f'{LOCAL}/{PAGE}': OLD})

    def test_a_second_run_changes_nothing_and_does_not_hash_again(self):
        self.put(LOGO, NEW)
        self.sync([record()])

        with mock.patch.object(FileSync, 'sha256_of_file') as hashing:
            report = self.sync([record()])

        hashing.assert_not_called()
        self.assertEqual(report.unchanged, 1)
        self.get.assert_not_called()

    def test_a_manual_edit_is_detected_and_reverted(self):
        self.put(PAGE, NEW)
        self.sync([record(PAGE)])
        self.put(PAGE, b'edited by hand', age=1800)

        report = self.sync([record(PAGE)])

        self.assertEqual(report.updated, [f'{LOCAL}/{PAGE}'])
        self.assertEqual(self.read(PAGE), NEW)
        self.assertIn(b'edited by hand', self.trashed().values())

    def test_a_recently_modified_file_is_left_alone(self):
        self.put(PAGE, OLD, age=60)

        report = self.sync([record(PAGE)])

        self.assertEqual(report.skipped, [{'file': f'{LOCAL}/{PAGE}', 'reason': 'recently_modified'}])
        self.assertEqual(self.read(PAGE), OLD)

    def test_origin_down_keeps_the_local_copy(self):
        self.put(PAGE, OLD)

        report = self.sync([record(PAGE)], requests.ConnectionError('down'))

        self.assertEqual(report.failed, [{'file': f'{LOCAL}/{PAGE}', 'reason': 'unreachable'}])
        self.assertEqual(self.read(PAGE), OLD)
        self.assertEqual(self.trashed(), {})

    def test_wrong_hash_keeps_the_local_copy(self):
        self.put(PAGE, OLD)

        report = self.sync([record(PAGE)], FakeResponse(content=b'something else'))

        self.assertEqual(report.failed, [{'file': f'{LOCAL}/{PAGE}', 'reason': 'hash_mismatch'}])
        self.assertEqual(self.read(PAGE), OLD)

    def test_the_origin_never_downloads_from_itself(self):
        self.put(PAGE, OLD)

        report = self.sync([record(PAGE, source=SELF), record(source=SELF)])

        self.get.assert_not_called()
        self.assertEqual([item['reason'] for item in report.failed], ['differs_from_database', 'missing_at_origin'])
        self.assertEqual(self.read(PAGE), OLD)

    def test_a_row_without_hash_is_neither_downloaded_nor_removed(self):
        self.put(PAGE, OLD)

        report = self.sync([record(PAGE, content=None), record(content=None)])

        self.get.assert_not_called()
        self.assertEqual(report.removed, [])
        self.assertEqual(self.read(PAGE), OLD)
        self.assertFalse(os.path.exists(self.path(LOGO)))

    def test_an_unregistered_file_goes_to_the_trash(self):
        self.put(LOGO, NEW)
        self.put('images/gallery/gone.jpg', OLD)

        report = self.sync([record()])

        self.assertEqual(report.removed, [f'{LOCAL}/images/gallery/gone.jpg'])
        self.assertFalse(os.path.exists(self.path('images/gallery/gone.jpg')))
        self.assertEqual(self.trashed(), {f'{LOCAL}/images/gallery/gone.jpg': OLD})

    def test_files_of_a_deleted_local_are_removed(self):
        self.put(LOGO, NEW)
        other = self.put(PAGE, OLD, local_id='b' * 32)

        self.sync([record()])

        self.assertFalse(os.path.exists(other))

    def test_nothing_outside_the_public_folders_is_touched(self):
        self.put(LOGO, NEW)
        others = [self.put(path, OLD) for path in ('notes.txt', 'images/notes.txt', 'other/a.html', 'pages/.gitkeep', 'pages/sub/a.html')]

        report = self.sync([record()])

        self.assertEqual(report.removed, [])
        for other in others:
            self.assertTrue(os.path.exists(other), other)

    def test_a_recent_unregistered_file_is_kept(self):
        self.put(LOGO, NEW)
        recent = self.put('images/logos/uploading.png', OLD, age=30)

        self.sync([record()])

        self.assertTrue(os.path.exists(recent))

    def test_an_empty_table_removes_nothing(self):
        orphan = self.put(LOGO, OLD)

        report = self.sync([])

        self.assertEqual(report.note, 'empty_table')
        self.assertTrue(os.path.exists(orphan))

    def test_a_failed_query_removes_nothing(self):
        orphan = self.put(LOGO, OLD)

        with mock.patch.object(FileSync, '_read_records', side_effect=SQLAlchemyError('boom')), mock.patch.object(FileSync, 'rollback'):
            report = FileSync.run_sync()

        self.assertEqual((report.status, report.note), ('failed', 'query_failed'))
        self.assertTrue(os.path.exists(orphan))

    def test_dry_run_reports_and_writes_nothing(self):
        orphan = self.put('images/gallery/gone.jpg', OLD)
        self.put(PAGE, OLD)

        report = self.sync([record(), record(PAGE)], dry_run=True)

        self.get.assert_not_called()
        self.assertEqual((report.downloaded, report.updated, report.removed),
                         ([f'{LOCAL}/{LOGO}'], [f'{LOCAL}/{PAGE}'], [f'{LOCAL}/images/gallery/gone.jpg']))
        self.assertTrue(os.path.exists(orphan))
        self.assertFalse(os.path.exists(self.path(LOGO)))
        self.assertEqual(self.read(PAGE), OLD)
        self.assertFalse(os.path.exists(self.work))

    def test_the_staging_mode_never_changes_files(self):
        with mock.patch.object(g, 'STAGING_MODE', True):
            report = self.sync([record()])

        self.assertEqual((report.status, report.note), ('skipped', 'staging'))
        self.get.assert_not_called()

    def test_two_syncs_do_not_run_at_the_same_time(self):
        with FileSync._exclusive_lock() as first:
            self.assertTrue(first)
            report = self.sync([record()])

        self.assertEqual((report.status, report.note), ('skipped', 'already_running'))

    def test_the_trash_is_emptied_after_30_days(self):
        old = os.path.join(self.work, 'trash', '20000101-000000', LOCAL)
        recent = os.path.join(self.work, 'trash', time.strftime(FileSync.TRASH_FORMAT), LOCAL)
        os.makedirs(old)
        os.makedirs(recent)
        self.put(LOGO, NEW)

        self.sync([record()])

        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(recent))

    def test_leftover_temporary_files_are_deleted(self):
        self.put(LOGO, NEW)
        leftover = self.put(f'images/logos/{FileSync.TMP_PREFIX}abc{FileSync.TMP_SUFFIX}', OLD)

        self.sync([record()])

        self.assertFalse(os.path.exists(leftover))


if __name__ == '__main__':
    unittest.main()
