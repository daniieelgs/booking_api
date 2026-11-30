"""Entregas duplicadas de la tarea de envío con MariaDB real (F1.7): una reentrega de Celery, o dos servidores barriendo a la vez, no
pueden producir dos correos. Cada hilo es una copia de la tarea con su propia sesión; el SMTP se sustituye por un contador.

La reentrega real de Celery (worker prefork matado a mitad de envío) se prueba con el patrón de test_zz_email_redelivery.py, que
es de uso local por su duración; aquí se comprueba la garantía que la sostiene: el claim atómico de la fila."""
import collections
import datetime
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import pytest

from tests.config_test import getUrl
from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals,
                                                           mint_admin_token, remove_public_folders)

pytestmark = pytest.mark.services

CONTENDERS = 50


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def reminder(app):
    from helpers import ReminderConfig as cfg
    cfg.invalidate_cache()  # la caché de ajustes es del proceso: no debe arrastrar el local de otro test
    delete_test_locals()
    db_execute('DELETE FROM reminder')
    client = app.test_client()
    seeded = configure(client, mint_admin_token(), lambda a, b, *args: _assert_equal(a, b), booking_timeout=-1,
                       set_smtp_settings=False, set_local_settings=False)
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    with mock.patch('globals.REMINDER_ENABLED', True):  # con el sistema apagado no se registraría el consentimiento
        r = client.post(getUrl('booking', 'local', seeded.local['id']), content_type='application/json', data=json.dumps({
            'client_name': 'Client Test', 'client_tlf': '600000000', 'client_email': 'client@example.com',
            'datetime_init': f"{day} {seeded.timetable[0]['opening_time']}", 'reminder_opt_in': True,
            'services_ids': [seeded.services[0]['id']], 'worker_id': seeded.workers[0]['id']}))
    assert r.status_code == 201, r.json
    booking_id = r.json['booking']['id']
    db_execute("INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated) "
               "VALUES (%s, 1, 'all', NOW(), NOW())", (seeded.local['id'],))
    with app.app_context():
        from helpers import ReminderClaim as rcl
        from models.booking import BookingModel
        from db import db
        booking = db.session.get(BookingModel, booking_id)
        row = rcl.create_reminder(booking_id, booking.datetime_init, 'email', datetime.datetime.utcnow() - datetime.timedelta(minutes=1))
        reminder_id = row.id
    yield reminder_id, booking_id
    cfg.invalidate_cache()
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def _assert_equal(a, b):
    assert a == b, f'{a!r} != {b!r}'


def run_concurrently(app, work, n=CONTENDERS):
    barrier = threading.Barrier(n)

    def task(_):
        with app.app_context():
            barrier.wait()
            return work()

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(task, range(n)))


def test_fifty_copies_of_the_task_send_exactly_one_mail(app, reminder):
    from helpers import ReminderSender as sender
    reminder_id, booking_id = reminder
    mails = []
    lock = threading.Lock()

    def fake_mail(local, booking, token, unsubscribe_link='', _uuid=None):
        with lock:
            mails.append(booking.id)
        return True

    with mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 60), \
            mock.patch.object(sender, 'send_reminder_booking_mail', fake_mail):
        outcomes = run_concurrently(app, lambda: sender.send_reminder(reminder_id))

    assert outcomes.count('sent') == 1, collections.Counter(outcomes)
    assert set(outcomes) <= {'sent', 'not_pending', 'not_claimed'}
    assert mails == [booking_id]
    assert db_query('SELECT status, attempts FROM reminder WHERE id = %s', (reminder_id,)) == [('sent', 1)]


def test_a_failing_send_is_retried_by_a_later_copy_and_delivers_once(app, reminder):
    from helpers import ReminderSender as sender
    reminder_id, booking_id = reminder
    state = {'fail': True, 'mails': 0}

    def flaky_mail(local, booking, token, unsubscribe_link='', _uuid=None):
        if state['fail']:
            return False
        state['mails'] += 1
        return True

    with mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 60), \
            mock.patch.object(sender, 'send_reminder_booking_mail', flaky_mail):
        first = run_concurrently(app, lambda: sender.send_reminder(reminder_id))
        assert first.count('failed') == 1, collections.Counter(first)  # una sola copia llegó a intentar el envío
        assert db_query('SELECT status, attempts FROM reminder WHERE id = %s', (reminder_id,)) == [('pending', 1)]

        state['fail'] = False
        # la hora la pone Python (UTC, como el código): el reloj del contenedor puede ir desfasado respecto al del equipo
        db_execute('UPDATE reminder SET next_attempt_at = %s WHERE id = %s',
                   (datetime.datetime.utcnow() - datetime.timedelta(minutes=1), reminder_id))
        second = run_concurrently(app, lambda: sender.send_reminder(reminder_id))

    assert second.count('sent') == 1
    assert state['mails'] == 1
    assert db_query('SELECT status, attempts FROM reminder WHERE id = %s', (reminder_id,)) == [('sent', 2)]
