"""`booking.datetime_created` con los triggers de MariaDB real (#162): el trigger `before_insert_booking` lo fija con `NOW()` en la hora del
servidor de BD (Madrid), no en UTC, y el barrido tiene que tratarlo así. Con SQLite no hay triggers, por eso esto solo se ve aquí."""
import datetime
import time
from unittest import mock

import pytest
import pytz

from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals, mint_admin_token,
                                                           remove_public_folders)

pytestmark = pytest.mark.services


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def local(app):
    from helpers import ReminderConfig as cfg
    cfg.invalidate_cache()
    delete_test_locals()
    db_execute('DELETE FROM reminder')
    seeded = configure(app.test_client(), mint_admin_token(), lambda a, b, *args: None, booking_timeout=-1, set_local_settings=False)
    yield seeded
    cfg.invalidate_cache()
    db_execute("DELETE FROM booking WHERE uuid_log = 'created-time-test'")
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def test_the_trigger_writes_server_time_not_utc(local):
    db_execute("INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, uuid_log, datetime_created, datetime_updated) "
               "VALUES (NOW() + INTERVAL 5 HOUR, NOW() + INTERVAL 6 HOUR, 2, %s, 'created-time-test', '2000-01-01 00:00:00', '2000-01-01 00:00:00')",
               (local.workers[0]['id'],))

    ((created, server_now, server_utc),) = db_query("SELECT b.datetime_created, NOW(), UTC_TIMESTAMP() FROM booking b WHERE uuid_log = 'created-time-test'")

    assert abs((created - server_now).total_seconds()) < 30  # lo que se pasó (año 2000) lo pisó el trigger con NOW()
    offset = (server_now - server_utc).total_seconds()
    assert offset in (3600, 7200), offset  # el servidor de la BD de pruebas está en la zona de Madrid, no en UTC


def test_a_booking_inserted_with_its_trigger_is_due_at_its_real_creation_instant_not_an_hour_later(app, local):
    from helpers import ReminderConfig as cfg
    from helpers import ReminderSweep as sweep
    local_id = local.local['id']
    db_execute("INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated) "
               "VALUES (%s, 1, 'all', UTC_TIMESTAMP(), UTC_TIMESTAMP())", (local_id,))
    queued = []
    with mock.patch('globals.REMINDER_ENABLED', True), mock.patch('globals.REMINDER_SWEEP_PAUSE_MS', 0), \
            mock.patch.object(sweep, 'set_key_if_absent', lambda *a, **k: True), app.app_context():
        assert cfg.get_snapshot().settings[local_id].enabled  # estampa la marca de activación
        time.sleep(1.5)  # la reserva debe crearse después de la marca (si no, vencería "antes de activar")
        (location,) = [r[0] for r in db_query('SELECT location FROM local WHERE id = %s', (local_id,))]
        start = datetime.datetime.now(pytz.timezone(location)).replace(tzinfo=None, microsecond=0) + datetime.timedelta(hours=5)
        db_execute("INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, client_tlf, client_email, uuid_log, datetime_created, "
                   "datetime_updated) VALUES (%s, %s, 2, %s, '600000009', 'created-time@example.com', 'created-time-test', NOW(), NOW())",
                   (start, start + datetime.timedelta(hours=1), local.workers[0]['id']))
        (booking_id,) = [r[0] for r in db_query("SELECT id FROM booking WHERE uuid_log = 'created-time-test'")]
        db_execute("INSERT INTO reminder_consent (booking_id, accepted, consent_text, datetime_created) VALUES (%s, 1, 'Texto', UTC_TIMESTAMP())",
                   (booking_id,))

        stats = sweep.sweep(queued.append, now=datetime.datetime.utcnow())

    ((due,), (utc_now,)) = [db_query('SELECT next_attempt_at FROM reminder WHERE booking_id = %s', (booking_id,))[0],
                            db_query('SELECT UTC_TIMESTAMP()')[0]]
    assert stats.created == 1, stats.summary()
    assert abs((due - utc_now).total_seconds()) < 30, (due, utc_now)  # vence al crearse (en UTC), no 1-2 h en el futuro
    assert stats.enqueued == 1 and len(queued) == 1  # y por eso sale en esta misma pasada
