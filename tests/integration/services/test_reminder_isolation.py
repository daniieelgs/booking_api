"""Aislamiento de los recordatorios con Redis, MariaDB y workers de Celery reales (F1.12): cada cola la consume su worker, con el worker de
recordatorios parado o saturado las reservas y sus tareas siguen igual de rápido, `/health` no confunde un worker con el otro, y dos beats
sobre la misma BD no duplican el envío.

Los procesos son los de producción (`celery worker -Q reminders -n reminders@host`, `celery beat` con el calendario de `make_celery_reminders`),
salvo la entrada (`worker_app_reminders.py`: barrido cada 2 s) y el pool `solo`."""
import datetime
import os
import re
import subprocess
import sys
import time
import uuid

import pytest
import pytz
import redis

from tests.integration.services.conftest import TEST_ENV, WORKER_ENV
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals, mint_admin_token,
                                                           remove_public_folders)
from tests.configure_local_base import configure

pytestmark = pytest.mark.services

ENTRY = 'tests.integration.services.worker_app_reminders.celery'
LOGS = os.path.join(os.getcwd(), 'tests', 'integration', 'services')
def succeeded_count(text, task):
    """Tareas terminadas con éxito según los logs JSON del worker (`task.finished`, #216): ya no existe la línea `Task x[id] succeeded` de Celery."""
    return sum(1 for line in text.splitlines()
               if '"event":"task.finished"' in line and '"state":"SUCCESS"' in line and re.search(rf'"task":"[^"]*{task}"', line))


REMINDER_ENV = {**TEST_ENV, **WORKER_ENV, 'FLASK_DEBUG': '1', 'EMAIL_TEST_MODE': 'True', 'REMINDER_ENABLED': 'True',
                'REMINDER_SETTINGS_CACHE_SECONDS': '1', 'REMINDER_SWEEP_PAUSE_MS': '0'}


@pytest.fixture(scope='module')
def app():
    return build_app()


def broker():
    return redis.Redis(host=TEST_ENV['REDIS_HOST'], port=int(TEST_ENV['REDIS_PORT']), password=TEST_ENV['REDIS_PASSWORD'], db=1)


@pytest.fixture(autouse=True)
def clean_queue():
    broker().delete('reminders')
    yield
    broker().delete('reminders')


class Proc:
    """Un proceso de Celery de prueba con su log; se termina solo al acabar el test."""

    def __init__(self, name, args, env=None):
        self.path = os.path.join(LOGS, f'celery-{name}.log')
        self.file = open(self.path, 'w')
        self.proc = subprocess.Popen([sys.executable, '-m', 'celery', '-A', ENTRY, *args], cwd=os.getcwd(), stdout=self.file,
                                     stderr=subprocess.STDOUT, env={**os.environ, **(env or REMINDER_ENV)})

    def text(self):
        self.file.flush()
        with open(self.path, errors='replace') as handle:
            return handle.read()

    def wait_for(self, needle, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if needle in self.text():
                return True
            assert self.proc.poll() is None, f'{self.path} terminó:\n' + self.text()[-2000:]
            time.sleep(0.3)
        pytest.fail(f'{self.path}: no apareció {needle!r} en {timeout} s:\n' + self.text()[-2500:])

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.file.close()


@pytest.fixture
def procs():
    started = []

    def start(name, args, env=None, ready='ready.'):
        proc = Proc(name, args, env)
        started.append(proc)
        proc.wait_for(ready)
        return proc

    yield start
    for proc in reversed(started):
        proc.stop()


def reminders_worker(procs):
    return procs('reminders-worker', ['worker', '-Q', 'reminders', '-n', 'reminders@%h', '--pool=solo', '--loglevel=info',
                                      '--without-gossip', '--without-mingle'])


def queue_length():
    return broker().llen('reminders')


def booking_status(booking_id):
    return db_query('SELECT s.status FROM booking b JOIN status s ON s.id = b.status_id WHERE b.id = %s', (booking_id,))[0][0]


def create_pending_booking(app, local):
    import json
    from tests.config_test import getUrl
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    payload = {'client_name': 'Client Test', 'client_tlf': '123456789', 'client_email': 'client@example.com',
               'datetime_init': f"{day} {local.timetable[0]['opening_time']}", 'services_ids': [local.services[0]['id']],
               'worker_id': local.workers[0]['id']}
    response = app.test_client().post(getUrl('booking', 'local', local.local['id']), data=json.dumps(payload), content_type='application/json')
    assert response.status_code == 201, response.json
    return response.json['booking']['id']


def wait_until(condition, timeout, message):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return time.time()
        time.sleep(0.3)
    pytest.fail(message() if callable(message) else message)


@pytest.fixture
def local(app):
    delete_test_locals()
    seeded = configure(app.test_client(), mint_admin_token(), lambda a, b, *args: None, booking_timeout=60)
    yield seeded
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def test_health_does_not_take_the_reminders_worker_for_the_email_worker(app, procs):
    client = app.test_client()
    assert client.get('/health').json == {'status': 'degraded'}  # sin ningún worker

    reminders_worker(procs)
    assert client.get('/health').json == {'status': 'degraded'}  # solo el de recordatorios: los emails siguen sin worker


def test_health_is_ok_with_the_email_worker_and_stays_ok_when_the_reminders_worker_stops(app, procs, celery_worker):
    client = app.test_client()
    assert client.get('/health').json == {'status': 'ok'}

    worker = reminders_worker(procs)
    assert client.get('/health').json == {'status': 'ok'}
    worker.stop()
    assert client.get('/health').json == {'status': 'ok'}  # el de recordatorios caído no degrada la API


def test_each_queue_is_consumed_only_by_its_own_worker(app, procs, celery_worker):
    from celery_app.tasks import send_reminder_task
    for _ in range(3):
        send_reminder_task.apply_async((987654321,))

    time.sleep(5)  # el worker de emails (priority,default) está vivo y NO debe llevarse los recordatorios
    assert queue_length() == 3

    worker = reminders_worker(procs)
    wait_until(lambda: queue_length() == 0, 30, 'el worker de recordatorios no consumió su cola')
    wait_until(lambda: succeeded_count(worker.text(), 'send_reminder_task') == 3, 30,
               'el worker de recordatorios no terminó las 3 tareas:\n' + worker.text()[-1500:])


def test_with_the_reminders_worker_stopped_and_a_backlog_bookings_still_work(app, local, celery_worker):
    from celery_app.tasks import check_booking_status, send_reminder_task
    for _ in range(300):
        send_reminder_task.apply_async((987654321,))
    assert queue_length() == 300
    booking_id = create_pending_booking(app, local)
    assert booking_status(booking_id) == 'P'

    started = time.time()
    check_booking_status.delay(booking_id)
    wait_until(lambda: booking_status(booking_id) == 'X', 15, 'el worker de emails se retrasó por el atasco de recordatorios')

    assert time.time() - started < 15
    assert queue_length() == 300  # nadie tocó los recordatorios


def test_a_saturated_reminders_worker_does_not_delay_the_booking_tasks(app, local, procs, celery_worker):
    from celery_app.tasks import check_booking_status, send_reminder_task
    worker = reminders_worker(procs)
    app.extensions['celery'].send_task('tests.integration.services.worker_app_reminders.slow_reminder', args=(25,), queue='reminders')
    wait_until(lambda: 'slow_reminder started' in worker.text(), 20, 'el worker no recibió la tarea lenta')
    for _ in range(100):
        send_reminder_task.apply_async((987654321,))
    booking_id = create_pending_booking(app, local)

    check_booking_status.delay(booking_id)
    finished = wait_until(lambda: booking_status(booking_id) == 'X', 15, 'el worker de emails se retrasó con el de recordatorios saturado')

    assert succeeded_count(worker.text(), 'slow_reminder') == 0  # sigue ocupado: la comprobación fue concurrente
    assert queue_length() > 0
    assert app.test_client().get('/health').json == {'status': 'ok'}
    assert finished is not None


def test_two_beats_on_the_same_database_send_a_reminder_once(app, local, procs, celery_worker):
    local_id = local.local['id']
    db_execute("INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated) "
               "VALUES (%s, 1, 'all', UTC_TIMESTAMP(), UTC_TIMESTAMP())", (local_id,))
    worker = reminders_worker(procs)
    run_id = uuid.uuid4().hex[:8]  # ficheros de estado únicos por ejecución: terminar un beat en Windows deja su pidfile
    state = [os.path.join(LOGS, f'celerybeat-test-{run_id}-{i}') for i in range(2)]
    beats = [procs(f'reminders-beat-{i}', ['beat', '--loglevel=info', '-s', state[i], f'--pidfile={state[i]}.pid'],
                   ready='beat: Starting...') for i in range(2)]
    # la primera pasada del barrido estampa la marca de activación; la reserva se crea después (si no, vencería "antes de activar")
    wait_until(lambda: db_query('SELECT COUNT(*) FROM local_reminder_activation WHERE local_id = %s', (local_id,))[0][0] == 1, 40,
               'el barrido no estampó la marca de activación:\n' + worker.text()[-1500:])

    (location,) = [r[0] for r in db_query('SELECT location FROM local WHERE id = %s', (local_id,))]
    start = datetime.datetime.now(pytz.timezone(location)).replace(tzinfo=None, microsecond=0) + datetime.timedelta(hours=5)
    db_execute('INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, client_tlf, client_email, uuid_log, datetime_created, '
               'datetime_updated) VALUES (%s, %s, 2, %s, %s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())',
               (start, start + datetime.timedelta(hours=1), local.workers[0]['id'], '600000009', 'two-beats@example.com', 'isolation-test'))
    (booking_id,) = [r[0] for r in db_query("SELECT id FROM booking WHERE uuid_log = 'isolation-test'")]
    db_execute("INSERT INTO reminder_consent (booking_id, accepted, consent_text, datetime_created) VALUES (%s, 1, 'Texto', UTC_TIMESTAMP())",
               (booking_id,))
    try:
        def diagnosis():
            return ('el recordatorio no llegó a "sent"\n'
                    f'booking={db_query("SELECT id, datetime_init, status_id, worker_id, datetime_created FROM booking WHERE id = %s", (booking_id,))}\n'
                    f'consent={db_query("SELECT accepted FROM reminder_consent WHERE booking_id = %s", (booking_id,))}\n'
                    f'workers={db_query("SELECT gw.worker_id FROM work_group_worker gw JOIN work_group g ON g.id = gw.work_group_id WHERE g.local_id = %s", (local_id,))}\n'
                    f'settings={db_query("SELECT enabled, rollout_mode, hours_before, min_minutes FROM local_reminder_settings WHERE local_id = %s", (local_id,))}\n'
                    f'reminders={db_query("SELECT status, attempts, next_attempt_at FROM reminder WHERE booking_id = %s", (booking_id,))}\n'
                    f'now={db_query("SELECT UTC_TIMESTAMP(), NOW()")}\n' + worker.text()[-1800:])
        wait_until(lambda: db_query('SELECT status FROM reminder WHERE booking_id = %s', (booking_id,)) == [('sent',)], 40, diagnosis)
        time.sleep(8)  # varias pasadas más de los dos beats: no puede aparecer nada nuevo

        assert db_query('SELECT status, attempts FROM reminder WHERE booking_id = %s', (booking_id,)) == [('sent', 1)]
        (reminder_id,) = [r[0] for r in db_query('SELECT id FROM reminder WHERE booking_id = %s', (booking_id,))]
        assert worker.text().count(f"Reminder '{reminder_id}' sent.") == 1
        for beat in beats:  # los dos beats programaron barridos de verdad
            assert beat.text().count('Sending due task') >= 3
        sweeps = succeeded_count(worker.text(), 'reminder_sweep')
        assert sweeps >= 6, sweeps  # más barridos que beats: todos concurrentes, un solo recordatorio
    finally:
        db_execute("DELETE FROM booking WHERE uuid_log = 'isolation-test'")
        for beat in beats:
            beat.stop()
        for path in state:
            for suffix in ('', '.pid', '.db', '.dat', '.bak', '.dir'):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)
