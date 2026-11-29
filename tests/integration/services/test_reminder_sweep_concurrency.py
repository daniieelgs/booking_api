"""El barrido con MariaDB real (F1.8): varios barridos a la vez no duplican filas, el tope por consulta aborta una consulta lenta sin
dejar nada en la conexión, el barrido corre en READ COMMITTED y la consulta de candidatas puede usar el índice de estado y fecha.

Cada hilo es un barrido con su propia sesión (como dos servidores o dos workers); el lock de Redis se desactiva a propósito para
comprobar que la garantía la da la BD (UNIQUE), no el lock."""
import datetime
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import pytest
import pytz
from sqlalchemy import event, text

from tests.config_test import getUrl
from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals,
                                                           mint_admin_token, remove_public_folders)

pytestmark = pytest.mark.services

CONTENDERS = 20


@pytest.fixture(scope='module')
def app():
    return build_app()


def _assert_equal(a, b):
    assert a == b, f'{a!r} != {b!r}'


@pytest.fixture
def booking(app):
    """Una reserva con consentimiento, a ~2 días, y el local con recordatorios activados. Devuelve (id de reserva, `now` UTC del barrido:
    20 h antes de la cita, cuando su recordatorio ya vence)."""
    from helpers import ReminderConfig as cfg
    cfg.invalidate_cache()
    delete_test_locals()
    db_execute('DELETE FROM reminder')
    client = app.test_client()
    seeded = configure(client, mint_admin_token(), lambda a, b, *args: _assert_equal(a, b), booking_timeout=-1,
                       set_smtp_settings=False, set_local_settings=False)
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    with mock.patch('globals.REMINDER_ENABLED', True):
        r = client.post(getUrl('booking', 'local', seeded.local['id']), content_type='application/json', data=json.dumps({
            'client_name': 'Client Test', 'client_tlf': '600000000', 'client_email': 'client@example.com',
            'datetime_init': f"{day} {seeded.timetable[0]['opening_time']}", 'reminder_opt_in': True,
            'services_ids': [seeded.services[0]['id']], 'worker_id': seeded.workers[0]['id']}))
    assert r.status_code == 201, r.json
    booking_id = r.json['booking']['id']
    db_execute("INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated) "
               "VALUES (%s, 1, 'all', NOW(), NOW())", (seeded.local['id'],))
    (start, location), = db_query('SELECT b.datetime_init, l.location FROM booking b JOIN worker w ON w.id = b.worker_id '
                                  'JOIN work_group_worker g ON g.worker_id = w.id JOIN work_group wg ON wg.id = g.work_group_id '
                                  'JOIN local l ON l.id = wg.local_id WHERE b.id = %s LIMIT 1', (booking_id,))
    now = pytz.timezone(location).localize(start).astimezone(pytz.utc).replace(tzinfo=None) - datetime.timedelta(hours=20)
    yield booking_id, now
    cfg.invalidate_cache()
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def run_concurrently(app, work, n=CONTENDERS):
    barrier = threading.Barrier(n)

    def task(_):
        with app.app_context():
            barrier.wait()
            return work()

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(task, range(n)))


def patched():
    return (mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SETTINGS_CACHE_SECONDS', 60),
            mock.patch('globals.REMINDER_SWEEP_PAUSE_MS', 0))


def test_twenty_sweeps_at_once_leave_one_row_and_count_it_once(app, booking):
    from helpers import ReminderSweep as sweep
    booking_id, now = booking
    queued, lock = [], threading.Lock()

    def enqueue(reminder_id):
        with lock:
            queued.append(reminder_id)

    p1, p2, p3 = patched()
    with p1, p2, p3, mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True):  # sin lock ni marcas: manda la BD
        stats = run_concurrently(app, lambda: sweep.sweep(enqueue, now=now))

    assert sum(s.created for s in stats) == 1, [s.created for s in stats]
    assert sum(s.errors for s in stats) == 0
    rows = db_query('SELECT booking_id, channel, status FROM reminder')
    assert rows == [(booking_id, 'email', 'pending')]
    assert set(queued) == {db_query('SELECT id FROM reminder')[0][0]}  # todas encolan la misma fila: el claim de F1.6 deja un envío


def test_a_second_sweep_does_not_read_the_booking_again(app, booking):
    from helpers import ReminderSweep as sweep
    _, now = booking
    p1, p2, p3 = patched()
    with p1, p2, p3, mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), app.app_context():
        first = sweep.sweep(lambda _id: None, now=now)
        second = sweep.sweep(lambda _id: None, now=now)

    assert (first.created, first.scanned, second.created, second.scanned) == (1, 1, 0, 0)


def test_a_slow_query_is_aborted_by_the_statement_timeout_and_leaves_nothing_on_the_connection(app, booking):
    from db import db
    from helpers import ReminderSweep as sweep
    _, now = booking
    p1, p2, p3 = patched()
    with p1, p2, p3, mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), \
            mock.patch('globals.REMINDER_DB_STATEMENT_TIMEOUT_S', 1), app.app_context():
        real = sweep._candidates

        def slow(session, *args):
            session.execute(text('SELECT SLEEP(5)')).scalar()  # el tope de 1 s la aborta antes de los 5 s
            return real(session, *args)

        with mock.patch.object(sweep, '_candidates', slow):
            started = datetime.datetime.now()
            stats = sweep.sweep(lambda _id: None, now=now)
            elapsed = (datetime.datetime.now() - started).total_seconds()

        assert stats.errors == 1 and stats.created == 0
        assert elapsed < 4, elapsed
        assert db_query('SELECT COUNT(*) FROM reminder') == [(0,)]
        # la conexión que vuelve al pool no conserva el tope ni el nivel de aislamiento del barrido
        assert db.session.execute(text('SELECT @@session.max_statement_time')).scalar() == 0
        assert db.session.execute(text('SELECT @@session.tx_isolation')).scalar() == 'REPEATABLE-READ'
        db.session.rollback()


def test_the_sweep_reads_in_read_committed(app, booking):
    from db import db
    from helpers import ReminderSweep as sweep
    _, now = booking
    seen = []
    p1, p2, p3 = patched()
    with p1, p2, p3, mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), app.app_context():
        real = sweep._candidates

        def spy(session, *args):
            seen.append((session.execute(text('SELECT @@session.tx_isolation')).scalar(),
                         session.execute(text('SELECT @@session.max_statement_time')).scalar()))
            return real(session, *args)

        with mock.patch.object(sweep, '_candidates', spy), mock.patch('globals.REMINDER_DB_STATEMENT_TIMEOUT_S', 7):
            sweep.sweep(lambda _id: None, now=now)
        db.session.rollback()

    assert seen == [('READ-COMMITTED', 7)]


def test_the_candidates_query_can_use_the_status_and_date_index(app, booking):
    from db import db
    from helpers import ReminderSweep as sweep
    _, now = booking
    captured = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if 'FROM booking' in statement and 'reminder_consent' in statement:
            captured.append((statement, parameters))

    p1, p2, p3 = patched()
    with p1, p2, p3, mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), app.app_context():
        event.listen(db.engine, 'before_cursor_execute', capture)
        try:
            sweep.sweep(lambda _id: None, now=now)
        finally:
            event.remove(db.engine, 'before_cursor_execute', capture)
        statement, parameters = captured[0]
        plan = db.session.connection().exec_driver_sql('EXPLAIN ' + statement, parameters).mappings().all()
        db.session.rollback()

    booking_row = next(r for r in plan if r['table'] == 'booking')
    assert 'ix_booking_status_datetime_init' in (booking_row['possible_keys'] or ''), plan
    # el anti-join contra `reminder` busca por la UNIQUE para cada candidata; no materializa (leer) toda la tabla de recordatorios
    assert 'MATERIALIZED' not in {r['select_type'] for r in plan}, plan
    reminder_row = next(r for r in plan if r['table'] == 'reminder')
    assert reminder_row['type'] in ('eq_ref', 'ref', 'system', 'const') or reminder_row['rows'] <= 1, plan
