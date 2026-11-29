"""Claim e idempotencia de los recordatorios con MariaDB real y cien hilos (F1.6): sin duplicados ni dobles envíos.

SQLite en memoria no es concurrente de verdad, por eso esta garantía se prueba aquí: InnoDB serializa los `UPDATE` de una fila y
el que llega después reevalúa el `WHERE`. Cada hilo usa su propia sesión (un contexto de aplicación por hilo)."""
import datetime
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.config_test import getUrl
from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals,
                                                           mint_admin_token, remove_public_folders)

pytestmark = pytest.mark.services

CONTENDERS = 100
NOW = datetime.datetime(2030, 6, 1, 8, 0)
START = datetime.datetime(2030, 6, 2, 12, 0)


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def booking_id(app):
    delete_test_locals()
    db_execute('DELETE FROM reminder')  # BD desechable; `recover_expired_claims` es global y no debe ver filas de otros tests
    client = app.test_client()
    seeded = configure(client, mint_admin_token(), lambda a, b, *args: _assert_equal(a, b), booking_timeout=-1,
                       set_smtp_settings=False, set_local_settings=False)
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    r = client.post(getUrl('booking', 'local', seeded.local['id']), content_type='application/json', data=json.dumps({
        'client_name': 'Client Test', 'client_tlf': '123456789', 'client_email': 'client@example.com',
        'datetime_init': f"{day} {seeded.timetable[0]['opening_time']}",
        'services_ids': [seeded.services[0]['id']], 'worker_id': seeded.workers[0]['id']}))
    assert r.status_code == 201, r.json
    yield r.json['booking']['id']
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def _assert_equal(a, b):
    assert a == b, f'{a!r} != {b!r}'


def run_concurrently(app, work, n=CONTENDERS):
    """Ejecuta `work()` en `n` hilos a la vez (cada uno con su contexto/sesión) y devuelve los resultados."""
    barrier = threading.Barrier(n)

    def task(_):
        with app.app_context():
            barrier.wait()
            return work()

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(task, range(n)))


def reminder_rows(booking_id):
    return db_query('SELECT id, status, attempts, channel FROM reminder WHERE booking_id = %s', (booking_id,))


def make_reminder(app, booking_id, due=NOW):
    from helpers import ReminderClaim as rcl
    with app.app_context():
        reminder = rcl.create_reminder(booking_id, START, 'email', due, now=NOW)
        return reminder.id


def test_a_hundred_threads_inserting_the_same_reminder_leave_exactly_one_row(app, booking_id):
    from helpers import ReminderClaim as rcl

    results = run_concurrently(app, lambda: rcl.create_reminder(booking_id, START, 'email', NOW, now=NOW) is not None)

    assert results.count(True) == 1
    assert len(reminder_rows(booking_id)) == 1


def test_a_hundred_threads_with_different_channels_still_leave_one_row(app, booking_id):
    from helpers import ReminderClaim as rcl
    channels = iter(['email', 'whatsapp'] * (CONTENDERS // 2))
    lock = threading.Lock()

    def work():
        with lock:
            channel = next(channels)
        return rcl.create_reminder(booking_id, START, channel, NOW, now=NOW) is not None

    results = run_concurrently(app, work)

    assert results.count(True) == 1
    assert len(reminder_rows(booking_id)) == 1


def test_a_hundred_claims_on_the_same_row_give_exactly_one_winner(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)

    results = run_concurrently(app, lambda: rcl.claim(reminder_id, now=NOW))

    assert results.count(1) == 1
    assert results.count(None) == CONTENDERS - 1
    assert [(r[1], r[2]) for r in reminder_rows(booking_id)] == [('sending', 1)]


def test_a_hundred_claims_that_also_change_the_channel_leave_a_consistent_row(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)

    results = run_concurrently(app, lambda: rcl.claim(reminder_id, channel='whatsapp', now=NOW))

    assert results.count(1) == 1
    assert [(r[1], r[2], r[3]) for r in reminder_rows(booking_id)] == [('sending', 1, 'whatsapp')]


def test_a_hundred_workers_closing_the_same_attempt_give_exactly_one_sent(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)
    with app.app_context():
        assert rcl.claim(reminder_id, now=NOW) == 1

    results = run_concurrently(app, lambda: rcl.mark_sent(reminder_id, 1, now=NOW))

    assert results.count(True) == 1
    assert [r[1] for r in reminder_rows(booking_id)] == ['sent']


def test_sent_versus_failed_race_has_a_single_outcome(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)
    with app.app_context():
        rcl.claim(reminder_id, now=NOW)
    flip = iter(range(CONTENDERS))
    lock = threading.Lock()

    def work():
        with lock:
            i = next(flip)
        return rcl.mark_sent(reminder_id, 1, now=NOW) if i % 2 else rcl.mark_failed(reminder_id, 1, now=NOW) is not None

    results = run_concurrently(app, work)

    assert sum(1 for r in results if r) == 1  # uno solo cierra la fila, sea como sea
    assert [r[1] for r in reminder_rows(booking_id)][0] in ('sent', 'pending')


def test_a_hundred_sweeps_recovering_an_expired_claim_rescue_it_once(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)
    with app.app_context():
        rcl.claim(reminder_id, now=NOW)
    later = NOW + datetime.timedelta(hours=1)

    results = run_concurrently(app, lambda: rcl.recover_expired_claims(now=later))

    assert sum(results) == 1
    assert [(r[1], r[2]) for r in reminder_rows(booking_id)] == [('pending', 1)]


def test_after_sent_a_hundred_new_claims_never_resend(app, booking_id):
    from helpers import ReminderClaim as rcl
    reminder_id = make_reminder(app, booking_id)
    with app.app_context():
        attempt = rcl.claim(reminder_id, now=NOW)
        assert rcl.mark_sent(reminder_id, attempt, now=NOW)

    results = run_concurrently(app, lambda: rcl.claim(reminder_id, channel='whatsapp', now=NOW + datetime.timedelta(days=9)))

    assert results == [None] * CONTENDERS
    assert [(r[1], r[2], r[3]) for r in reminder_rows(booking_id)] == [('sent', 1, 'email')]
