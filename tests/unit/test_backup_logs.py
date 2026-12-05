"""helpers/Backup.py backup_logs: sube los ficheros de log de ayer con los nombres nuevos (#216)."""
import datetime
import os
import tempfile
import unittest
from unittest import mock

from helpers import Backup


class TestBackupLogs(unittest.TestCase):

    def test_uploads_only_yesterdays_existing_files_of_each_service(self):
        directory = tempfile.mkdtemp(prefix='booking-backup-logs-')
        day = lambda delta: (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=delta)).strftime('%Y-%m-%d')
        for name in ('app', 'celery', 'error'):  # no hay reminders ese día
            open(os.path.join(directory, f'{name}-{day(1)}.jsonl'), 'w').close()
        open(os.path.join(directory, f'app-{day(0)}.jsonl'), 'w').close()  # hoy: no se sube
        open(os.path.join(directory, f'app-{day(2)}.jsonl'), 'w').close()  # anteayer: no se sube
        with mock.patch.object(Backup, 'LOG_DIR', directory), mock.patch.object(Backup, 'upload_file') as upload:
            Backup.backup_logs('u1')
        uploaded = sorted(os.path.basename(c.args[0]) for c in upload.call_args_list)
        self.assertEqual(uploaded, sorted(f'{n}-{day(1)}.jsonl' for n in ('app', 'celery', 'error')))

    def test_no_files_no_uploads(self):
        with mock.patch.object(Backup, 'LOG_DIR', tempfile.mkdtemp()), mock.patch.object(Backup, 'upload_file') as upload:
            Backup.backup_logs()
        upload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
