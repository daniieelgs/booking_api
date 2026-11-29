"""Despliegue gradual de recordatorios con MariaDB real (F1.9), de punta a punta con el barrido de F1.8: sin inscritos no sale nada,
`allow` deja pasar solo al cliente inscrito, `advance` al resto por frecuencia y `rollback` da de baja solo su etapa."""
import datetime
import json
from unittest import mock

import pytest
import pytz

from tests.config_test import getUrl
from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals,
                                                           mint_admin_token, remove_public_folders)

pytestmark = pytest.mark.services


@pytest.fixture(scope='module')
def app():
    return build_app()


def _assert_equal(a, b):
    assert a == b, f'{a!r} != {b!r}'


@pytest.fixture
def local(app):
    """Un local en modo `allowlist` con dos clientes que aceptaron recordatorios y tienen cita a la misma hora (el primero reservó por la
    API; el segundo se inserta igual a mano). Devuelve (id del local, `now` UTC del barrido: 20 h antes de la cita, teléfono del 1.º, del 2.º)."""
    from helpers import ReminderConfig as cfg
    cfg.invalidate_cache()
    delete_test_locals()
    db_execute("DELETE FROM booking WHERE uuid_log = 'rollout-test'")  # la reserva insertada a mano no cuelga del local
    db_execute('DELETE FROM reminder')
    client = app.test_client()
    seeded = configure(client, mint_admin_token(), lambda a, b, *args: _assert_equal(a, b), booking_timeout=-1,
                       set_smtp_settings=False, set_local_settings=False)
    local_id = seeded.local['id']
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    with mock.patch('globals.REMINDER_ENABLED', True):
        r = client.post(getUrl('booking', 'local', local_id), content_type='application/json', data=json.dumps({
            'client_name': 'Client One', 'client_tlf': '600000001', 'client_email': 'one@example.com',
            'datetime_init': f"{day} {seeded.timetable[0]['opening_time']}", 'reminder_opt_in': True,
            'services_ids': [seeded.services[0]['id']], 'worker_id': seeded.workers[0]['id']}))
    assert r.status_code == 201, r.json
    first_id = r.json['booking']['id']
    db_execute("INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated) "
               "VALUES (%s, 1, 'allowlist', NOW(), NOW())", (local_id,))
    (start, end, status_id, worker_id, created), = db_query(
        'SELECT datetime_init, datetime_end, status_id, worker_id, datetime_created FROM booking WHERE id = %s', (first_id,))
    db_execute('INSERT INTO client (local_id, phone_norm, datetime_created) VALUES (%s, %s, NOW())', (local_id, '34600000002'))
    (second_client,), = db_query('SELECT id FROM client WHERE local_id = %s AND phone_norm = %s', (local_id, '34600000002'))
    db_execute('INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, client_tlf, client_email, client_id, uuid_log, '
               'datetime_created, datetime_updated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
               (start, end, status_id, worker_id, '600000002', 'two@example.com', second_client, 'rollout-test', created, created))
    (second_id,), = db_query("SELECT id FROM booking WHERE uuid_log = 'rollout-test'")
    db_execute("INSERT INTO reminder_consent (booking_id, accepted, consent_text, datetime_created) VALUES (%s, 1, 'Texto', NOW())",
               (second_id,))
    (location,), = db_query('SELECT location FROM local WHERE id = %s', (local_id,))
    now = pytz.timezone(location).localize(start).astimezone(pytz.utc).replace(tzinfo=None) - datetime.timedelta(hours=20)
    yield local_id, now
    cfg.invalidate_cache()
    db_execute("DELETE FROM booking WHERE uuid_log = 'rollout-test'")
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def sweep_once(app, now):
    from helpers import ReminderSweep as sweep
    from helpers import ReminderConfig as cfg
    cfg.invalidate_cache()
    with mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SWEEP_PAUSE_MS', 0), \
            mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), app.app_context():
        return sweep.sweep(lambda _id: None, now=now)


def reminder_phones():
    return sorted(p for (p,) in db_query('SELECT c.phone_norm FROM reminder r JOIN booking b ON b.id = r.booking_id '
                                         'JOIN client c ON c.id = b.client_id'))


def test_the_rollout_decides_who_gets_a_reminder(app, local):
    from helpers import ReminderRollout as rr
    local_id, now = local

    assert sweep_once(app, now).created == 0 and reminder_phones() == []  # allowlist vacía: nadie

    with app.app_context():
        result = rr.allow(local_id, ['600000001'], now=now)
    assert (result.added, result.not_found) == (1, [])
    assert sweep_once(app, now).created == 1 and reminder_phones() == ['34600000001']  # solo el inscrito

    with app.app_context():
        advanced = rr.advance(local_id, 100, now=now)
    assert (advanced.universe, advanced.added, advanced.already) == (2, 1, 1)
    assert db_query('SELECT rollout_mode, rollout_percent FROM local_reminder_settings WHERE local_id = %s', (local_id,)) == \
        [('percent', 100)]
    assert sweep_once(app, now).created == 1 and reminder_phones() == ['34600000001', '34600000002']  # el resto entra al avanzar


def test_rolling_back_a_stage_removes_only_that_stage_and_keeps_the_reminders_created(app, local):
    from helpers import ReminderRollout as rr
    local_id, now = local
    with app.app_context():
        rr.allow(local_id, ['600000001'], now=now)
        rr.advance(local_id, 100, now=now)
    sweep_once(app, now)

    with app.app_context():
        result = rr.rollback(local_id, 100, now=now)

    assert result.removed == 1  # el que entró por la etapa; el inscrito a mano se queda
    assert db_query('SELECT c.phone_norm, e.source FROM reminder_enrollment e JOIN client c ON c.id = e.client_id') == \
        [('34600000001', 'allowlist')]
    assert db_query('SELECT rollout_mode, rollout_percent FROM local_reminder_settings WHERE local_id = %s', (local_id,)) == \
        [('percent', 50)]
    assert len(reminder_phones()) == 2  # los recordatorios ya creados no se tocan


def test_dry_run_leaves_the_database_untouched(app, local):
    from helpers import ReminderRollout as rr
    local_id, now = local

    with app.app_context():
        rr.advance(local_id, 100, dry_run=True, now=now)
        rr.allow(local_id, ['600000001'], dry_run=True, now=now)

    assert db_query('SELECT COUNT(*) FROM reminder_enrollment') == [(0,)]
    assert db_query('SELECT rollout_mode, rollout_percent FROM local_reminder_settings WHERE local_id = %s', (local_id,)) == \
        [('allowlist', 0)]
