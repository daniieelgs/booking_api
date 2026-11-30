"""Las sentencias SQL del runbook (`docs/reminders.md`) contra MariaDB real (F1.10): se extraen del propio documento y se ejecutan en el
orden en que aparecen, sobre un local sintético, así que el runbook no puede quedarse con una sentencia que ya no funciona."""
import re
from pathlib import Path

import pytest

from tests.integration.services.config_integration import db_connection, db_execute, db_query

pytestmark = pytest.mark.services

DOC = Path(__file__).resolve().parents[3] / 'docs' / 'reminders.md'
LOCAL = 'f' * 32


def sql_blocks():
    return re.findall(r'```sql\n(.*?)```', DOC.read_text(encoding='utf-8'), re.S)


@pytest.fixture
def local():
    """Un local con un worker en un grupo y tres recordatorios: uno `pending` atrasado, uno `sending` con el claim caducado y uno `sent`."""
    def clean():
        db_execute("DELETE FROM booking WHERE uuid_log = 'runbook-test'")
        db_execute('DELETE FROM local WHERE id = %s', (LOCAL,))  # cascada: ajustes, franja, bloqueos, grupos
        db_execute("DELETE FROM worker WHERE name = 'runbook-worker'")
    clean()
    db_execute("INSERT INTO local (id, name, tlf, email, location, password, uuid_log, datetime_created, datetime_updated) "
               "VALUES (%s, 'Runbook', '600000000', 'runbook@example.com', 'Europe/Madrid', 'x', 'runbook-test', NOW(), NOW())", (LOCAL,))
    db_execute("INSERT INTO worker (name, datetime_created, datetime_updated) VALUES ('runbook-worker', NOW(), NOW())")
    (worker,), = db_query("SELECT id FROM worker WHERE name = 'runbook-worker'")
    db_execute("INSERT INTO work_group (name, local_id, datetime_created, datetime_updated) VALUES ('G', %s, NOW(), NOW())", (LOCAL,))
    (group,), = db_query('SELECT id FROM work_group WHERE local_id = %s', (LOCAL,))
    db_execute('INSERT INTO work_group_worker (work_group_id, worker_id) VALUES (%s, %s)', (group, worker))
    for day, (status, attempts, minutes_ago) in enumerate((('pending', 0, 120), ('sending', 1, 5), ('sent', 1, 1440)), 1):
        db_execute("INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, uuid_log, datetime_created, datetime_updated) "
                   "VALUES (NOW() + INTERVAL %s DAY, NOW() + INTERVAL %s DAY + INTERVAL 1 HOUR, 2, %s, 'runbook-test', NOW(), NOW())",
                   (day, day, worker))
        (booking_id,), = db_query("SELECT MAX(id) FROM booking WHERE uuid_log = 'runbook-test'")
        db_execute("INSERT INTO reminder (booking_id, appointment_start, channel, status, attempts, next_attempt_at, datetime_created, "
                   "datetime_updated) SELECT id, datetime_init, 'email', %s, %s, UTC_TIMESTAMP() - INTERVAL " + str(int(minutes_ago)) +
                   " MINUTE, NOW(), NOW() FROM booking WHERE id = %s", (status, attempts, booking_id))
    yield LOCAL
    clean()


def run(sql):
    """Ejecuta un bloque tal cual con el id de prueba y devuelve `[(columnas, filas)]` de cada `SELECT`."""
    cnx = db_connection()
    try:
        results = []
        cursor = cnx.cursor()
        for result in cursor.execute(sql.replace('ID_DEL_LOCAL', LOCAL), multi=True):
            if result.with_rows:
                results.append((result.column_names, result.fetchall()))
        return results
    finally:
        cnx.close()


def test_the_runbook_has_its_sql_blocks():
    assert len(sql_blocks()) == 9  # activar (4), vigilar, bloquear, apagar (2) y quitar la franja; si cambia, revisa los tests de abajo


def test_every_sql_block_runs_in_document_order_and_does_what_it_says(local):
    sets = [rows for block in sql_blocks() for columns, rows in run(block)
            if columns and columns[0] in ('filas_cambiadas', 'filas_borradas', 'filas_descartadas')]

    assert sets, 'ningún bloque devolvió su contador de filas'
    # los bloques con "debe ser 1" cambian, borran o descartan exactamente una fila
    assert [rows for rows in sets if rows != [(1,)]] == [], sets

    # estado final tras activar, vigilar, bloquear, desbloquear, apagar, descartar y quitar la franja
    (enabled, mode, link, hours, minutes, text), = db_query(
        'SELECT enabled, rollout_mode, unsubscribe_link, hours_before, min_minutes, consent_text FROM local_reminder_settings WHERE local_id = %s', (LOCAL,))
    assert (enabled, mode, hours, minutes) == (0, 'allowlist', 24, 60)
    assert link == f'https://www.example.com/recordatorios/baja/{LOCAL}/{{booking_token}}'
    assert 'correo electrónico' in text
    assert db_query('SELECT COUNT(*) FROM local_reminder_quiet_hours WHERE local_id = %s', (LOCAL,)) == [(0,)]
    assert db_query('SELECT COUNT(*) FROM blocked_email WHERE local_id = %s', (LOCAL,)) == [(0,)]
    # el descarte solo toca los `pending` del local
    assert sorted(db_query('SELECT status FROM reminder r JOIN booking b ON b.id = r.booking_id WHERE b.uuid_log = %s', ('runbook-test',))) == \
        [('abandoned',), ('sending',), ('sent',)]


def test_the_review_queries_see_the_stuck_reminders(local):
    review = [block for block in sql_blocks() if 'GROUP BY r.status' in block]
    assert len(review) == 1

    (columns_a, summary), (columns_b, stuck) = run(review[0])

    assert columns_a == ('status', 'con_intentos', 'n')
    assert sorted(summary) == [('pending', 0, 1), ('sending', 1, 1), ('sent', 1, 1)]
    assert sorted(row[3] for row in stuck) == ['pending', 'sending']  # el pendiente atrasado y el claim caducado; no el enviado


def test_the_discard_block_leaves_other_locals_alone(local):
    db_execute("INSERT INTO local (id, name, tlf, email, location, password, uuid_log, datetime_created, datetime_updated) "
               "VALUES (%s, 'Other', '600000001', 'other@example.com', 'Europe/Madrid', 'x', 'runbook-test', NOW(), NOW())", ('e' * 32,))
    try:
        db_execute("INSERT INTO worker (name, datetime_created, datetime_updated) VALUES ('runbook-worker', NOW(), NOW())")
        (other_worker,) = [w for (w,) in db_query("SELECT MAX(id) FROM worker WHERE name = 'runbook-worker'")]
        db_execute("INSERT INTO work_group (name, local_id, datetime_created, datetime_updated) VALUES ('G', %s, NOW(), NOW())", ('e' * 32,))
        (group,), = db_query('SELECT id FROM work_group WHERE local_id = %s', ('e' * 32,))
        db_execute('INSERT INTO work_group_worker (work_group_id, worker_id) VALUES (%s, %s)', (group, other_worker))
        db_execute("INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, uuid_log, datetime_created, datetime_updated) "
                   "VALUES (NOW() + INTERVAL 5 DAY, NOW() + INTERVAL 5 DAY + INTERVAL 1 HOUR, 2, %s, 'runbook-test', NOW(), NOW())", (other_worker,))
        db_execute("INSERT INTO reminder (booking_id, appointment_start, channel, status, attempts, next_attempt_at, datetime_created, datetime_updated) "
                   "SELECT id, datetime_init, 'email', 'pending', 0, UTC_TIMESTAMP(), NOW(), NOW() FROM booking WHERE worker_id = %s", (other_worker,))
        discard = [block for block in sql_blocks() if "SET r.status = 'abandoned'" in block]
        assert len(discard) == 1

        run(discard[0])

        assert db_query('SELECT r.status FROM reminder r JOIN booking b ON b.id = r.booking_id WHERE b.worker_id = %s', (other_worker,)) == [('pending',)]
    finally:
        db_execute('DELETE FROM local WHERE id = %s', ('e' * 32,))
