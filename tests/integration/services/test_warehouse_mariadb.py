"""ETL del almacén (#222) contra MariaDB 10.5 real, como en producción: el esquema `booking_dw` se crea con la migración versionada
(`warehouse-M1-schema.sql`, dos veces: es idempotente), el usuario es el mismo de la API con `GRANT` sobre `booking_dw`, los triggers de `booking`
reescriben `datetime_updated` de verdad y el SQL de `INSERT ... ON DUPLICATE KEY UPDATE` se ejecuta (en los tests unitarios solo existía como SQLite).
"""
import datetime
import threading
from pathlib import Path

import mysql.connector
import pytest
from sqlalchemy import create_engine, text

from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals, mint_admin_token,
                                                           remove_public_folders)

pytestmark = pytest.mark.services

ROOT = Path(__file__).resolve().parents[3]
DW_URI = 'mysql+pymysql://test_user:test-pw@127.0.0.1:3317/booking_dw'
STATUS = {'P': 1, 'C': 2, 'D': 3, 'X': 4}


def root_exec(sql, multi=False):
    cnx = mysql.connector.connect(user='root', password='test-root-pw', host='127.0.0.1', port=3317, autocommit=True)
    try:
        cur = cnx.cursor()
        if multi:
            for _ in cur.execute(sql, multi=True):
                pass
        else:
            cur.execute(sql)
    finally:
        cnx.close()


def apply_migration():
    """El fichero versionado tal cual, sin `USE` propio de otra cosa: es lo que ejecutaría el dueño."""
    root_exec((ROOT / 'docs/migrations/warehouse-M1-schema.sql').read_text(encoding='utf-8'), multi=True)


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def dw():
    """Esquema `booking_dw` limpio, creado con la migración (dos veces), con acceso para el usuario de la API."""
    root_exec('DROP DATABASE IF EXISTS booking_dw')
    apply_migration()
    apply_migration()  # idempotente
    root_exec("GRANT SELECT, INSERT, UPDATE, DELETE ON booking_dw.* TO 'test_user'@'%'")
    engine = create_engine(DW_URI, pool_pre_ping=True)
    yield engine
    engine.dispose()
    root_exec('DROP DATABASE IF EXISTS booking_dw')


@pytest.fixture
def seeded(app):
    delete_test_locals()
    client = app.test_client()
    lb = configure(client, mint_admin_token(), lambda a, b, *args: (_ for _ in ()).throw(AssertionError(f'{a!r} != {b!r}')) if a != b else None,
                   booking_timeout=-1, set_smtp_settings=False, set_local_settings=False)
    yield lb
    delete_test_locals([lb.local['id']])
    remove_public_folders([lb.local['id']])


def insert_booking(seeded, day_offset, hour=11, minutes=30, status='C', worker=True, services=None, tlf='600123456'):
    start = (datetime.datetime.now().replace(minute=0, second=0, microsecond=0) + datetime.timedelta(days=day_offset)).replace(hour=hour)
    db_execute("INSERT INTO booking (datetime_init, datetime_end, client_name, client_tlf, client_email, comment, status_id, worker_id, uuid_log, "
               "datetime_created, datetime_updated) VALUES (%s, %s, 'Nombre Secreto', %s, 'secreto@example.com', 'comentario privado', %s, %s, 'etl-test', NOW(), NOW())",
               (start, start + datetime.timedelta(minutes=minutes), tlf, STATUS[status], seeded.workers[0]['id'] if worker else None))
    (booking_id,), = db_query("SELECT MAX(id) FROM booking WHERE uuid_log = 'etl-test'")
    for service in services or [seeded.services[0]['id']]:
        db_execute('INSERT INTO service_booking (service_id, booking_id, datetime_created, datetime_updated) VALUES (%s, %s, NOW(), NOW())', (service, booking_id))
    return booking_id


def etl(app, dw, **kw):
    from helpers.WarehouseEtl import run_etl
    with app.app_context():
        return run_etl(dw, **kw)


def dw_query(dw, sql, **params):
    with dw.connect() as conn:
        return conn.execute(text(sql), params).all()


@pytest.fixture(autouse=True)
def clean_bookings():
    db_execute("DELETE FROM booking WHERE uuid_log = 'etl-test'")
    yield
    db_execute("DELETE FROM booking WHERE uuid_log = 'etl-test'")


def test_backfill_copies_facts_summaries_and_no_personal_data(app, dw, seeded):
    local_id = seeded.local['id']
    price = float(seeded.services[0]['price'])
    first = insert_booking(seeded, 3, hour=10, status='C')
    insert_booking(seeded, 3, hour=12, status='X')
    no_worker = insert_booking(seeded, 4, worker=False)

    stats = etl(app, dw)

    assert stats.backfill  # otras pruebas dejan reservas sin local resoluble: no se cuentan aquí
    rows = dw_query(dw, 'SELECT booking_id, status, price, worker_id FROM fact_booking WHERE local_id = :l ORDER BY booking_id', l=local_id)
    assert len(rows) == 3
    assert (rows[0].booking_id, rows[0].status, float(rows[0].price)) == (first, 'C', price)
    assert next(r for r in rows if r.booking_id == no_worker).worker_id is None
    day = dw_query(dw, 'SELECT SUM(active), SUM(cancelled), SUM(revenue) FROM sum_day WHERE local_id = :l', l=local_id)[0]
    assert (int(day[0]), int(day[1]), float(day[2])) == (2, 1, price * 2)
    # ningún valor personal en ninguna tabla del almacén
    tables = [r[0] for r in dw_query(dw, 'SHOW TABLES')]
    dump = ' '.join(str(v) for t in tables for row in dw_query(dw, f'SELECT * FROM {t}') for v in row).lower()
    for secret in ('secreto', '600123456', 'example.com', 'privado'):
        assert secret not in dump


def test_rerun_is_idempotent_with_on_duplicate_key_update(app, dw, seeded):
    insert_booking(seeded, 3)
    insert_booking(seeded, 5, hour=15)
    etl(app, dw)
    tables = [r[0] for r in dw_query(dw, 'SHOW TABLES')]
    before = {t: dw_query(dw, f'SELECT COUNT(*) FROM {t}')[0][0] for t in tables}
    etl(app, dw)
    etl(app, dw)
    assert {t: dw_query(dw, f'SELECT COUNT(*) FROM {t}')[0][0] for t in tables} == before


def test_real_triggers_move_datetime_updated_so_status_changes_flow_through(app, dw, seeded):
    booking_id = insert_booking(seeded, 3)
    etl(app, dw)
    assert dw_query(dw, 'SELECT status FROM fact_booking WHERE booking_id = :b', b=booking_id)[0][0] == 'C'
    (before,), = db_query('SELECT datetime_updated FROM booking WHERE id = %s', (booking_id,))
    db_execute('UPDATE booking SET status_id = %s WHERE id = %s', (STATUS['X'], booking_id))
    (after,), = db_query('SELECT datetime_updated FROM booking WHERE id = %s', (booking_id,))
    assert after >= before
    stats = etl(app, dw)
    assert not stats.backfill and stats.bookings >= 1
    assert dw_query(dw, 'SELECT status FROM fact_booking WHERE booking_id = :b', b=booking_id)[0][0] == 'X'


def test_price_is_frozen_once_the_booking_is_closed(app, dw, seeded):
    service_id = seeded.services[0]['id']
    price = float(seeded.services[0]['price'])
    booking_id = insert_booking(seeded, 3)
    etl(app, dw)
    db_execute('UPDATE booking SET status_id = %s WHERE id = %s', (STATUS['D'], booking_id))
    etl(app, dw)
    db_execute('UPDATE service SET price = %s WHERE id = %s', (price + 50, service_id))
    db_execute('UPDATE booking SET comment = %s WHERE id = %s', ('toque', booking_id))
    etl(app, dw)
    row = dw_query(dw, 'SELECT status, price FROM fact_booking WHERE booking_id = :b', b=booking_id)[0]
    assert (row[0], float(row[1])) == ('D', price)


def test_a_booking_deleted_by_hand_is_marked_cancelled_but_retention_keeps_old_ones(app, dw, seeded):
    recent = insert_booking(seeded, 3)
    old = insert_booking(seeded, -200, status='D')
    etl(app, dw)
    db_execute('DELETE FROM booking WHERE id IN (%s, %s)', (recent, old))
    stats = etl(app, dw)
    assert stats.reconciled_deleted == 1
    assert dw_query(dw, 'SELECT status, source_deleted FROM fact_booking WHERE booking_id = :b', b=recent)[0] == ('X', 1)
    assert dw_query(dw, 'SELECT status, source_deleted FROM fact_booking WHERE booking_id = :b', b=old)[0] == ('D', 0)


def test_closed_periods_are_frozen_once(app, dw, seeded):
    insert_booking(seeded, -75, status='D')
    etl(app, dw)
    months = dw_query(dw, "SELECT period_start, frozen_at FROM sum_period_clients WHERE local_id = :l AND period = 'M'", l=seeded.local['id'])
    # sin cliente (client_id NULL) no hay clientes que contar, pero el esquema y el congelado funcionan sin error
    etl(app, dw)
    assert dw_query(dw, "SELECT COUNT(*) FROM sum_period_clients WHERE local_id = :l AND period = 'M'", l=seeded.local['id'])[0][0] == len(months)


def test_connection_is_bounded_and_the_etl_query_uses_the_new_index(app, dw, seeded, monkeypatch):
    import helpers.WarehouseEtl as W
    monkeypatch.setattr(W.g, 'WAREHOUSE_DATABASE_URI', DW_URI)
    monkeypatch.setattr(W.g, 'WAREHOUSE_STATEMENT_TIMEOUT_S', 7)
    monkeypatch.setattr(W, '_engine', None)
    engine = W.warehouse_engine()
    try:
        with engine.connect() as conn:
            assert float(conn.execute(text('SELECT @@max_statement_time')).scalar()) == 7.0
            assert conn.execute(text('SELECT @@tx_isolation')).scalar() == 'READ-COMMITTED'
    finally:
        engine.dispose()
    plan = db_query("EXPLAIN SELECT id, datetime_init FROM booking WHERE datetime_updated > '2030-01-01' ORDER BY datetime_updated, id LIMIT 500")
    assert 'ix_booking_datetime_updated' in str(plan)


def test_two_etls_at_the_same_time_do_not_duplicate_or_fail(app, dw, seeded):
    for i in range(6):
        insert_booking(seeded, 2 + i, hour=9 + i)
    errors = []

    def run():
        try:
            etl(app, dw)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    # una transacción puede perder una carrera por un bloqueo; lo que no puede pasar es dejar duplicados ni datos a medias
    etl(app, dw)
    assert dw_query(dw, 'SELECT COUNT(*), COUNT(DISTINCT booking_id) FROM fact_booking WHERE local_id = :l', l=seeded.local['id'])[0] == (6, 6)
    assert dw_query(dw, 'SELECT SUM(active) FROM sum_day WHERE local_id = :l', l=seeded.local['id'])[0][0] == 6
    assert not [e for e in errors if 'Deadlock' not in str(e) and 'Lock wait' not in str(e)], errors


def test_dry_run_writes_nothing_on_the_real_database(app, dw, seeded):
    insert_booking(seeded, 3)
    stats = etl(app, dw, dry_run=True)
    assert stats.dry_run and stats.bookings >= 1
    tables = [r[0] for r in dw_query(dw, 'SHOW TABLES')]
    assert sum(dw_query(dw, f'SELECT COUNT(*) FROM {t}')[0][0] for t in tables) == 0
