"""Precio por reserva (#340) contra MariaDB 10.5 real: el disparador rellena el precio (también para un servidor con el código anterior, que no lo
envía) y las migraciones versionadas se pueden reaplicar y rellenan las líneas antiguas con el precio de cuando se crearon."""
import datetime
from pathlib import Path

import mysql.connector
import pytest

from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_connection, db_execute, db_query, delete_test_locals,
                                                           mint_admin_token, remove_public_folders)

pytestmark = pytest.mark.services

ROOT = Path(__file__).resolve().parents[3]
M1, M2 = 'prices-M1-service-booking-price.sql', 'prices-M2-backfill.sql'
# ids de servicio que M2 trata: (id, nombre, precio vigente)
SERVICES = ((1, 'Corte', 20), (12, 'Senior', 15))


def run_file(name):
    """El fichero versionado tal cual, como root: es lo que ejecutaría el dueño."""
    from globals import DATABASE_NAME
    cnx = mysql.connector.connect(user='root', password='test-root-pw', host='127.0.0.1', port=3317, database=DATABASE_NAME, autocommit=True)
    try:
        cursor = cnx.cursor()
        for result in cursor.execute((ROOT / 'docs/migrations' / name).read_text(encoding='utf-8'), multi=True):
            if result.with_rows:
                result.fetchall()
    finally:
        cnx.close()


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def seeded(app):
    """Local con horario y un grupo de trabajo, con dos servicios cuyos ids son los que trata M2."""
    delete_test_locals()
    local = configure(app.test_client(), mint_admin_token(), lambda a, b, *args: None, set_smtp_settings=False, set_local_settings=False,
                      set_services=False, set_workers=False)
    ids = ','.join(str(i) for i, _, _ in SERVICES)
    assert db_query(f'SELECT id FROM service WHERE id IN ({ids})') == [], 'la BD de pruebas tiene restos con esos ids'
    for service_id, name, price in SERVICES:
        db_execute('INSERT INTO service (id, name, duration, price, work_group_id) VALUES (%s, %s, 30, %s, %s)',
                   (service_id, name, price, local.work_groups[0]['id']))
    yield local
    db_execute("DELETE FROM booking WHERE uuid_log = 'price-test'")
    delete_test_locals(local.locals)
    remove_public_folders(local.locals)


def insert_line(service_id, at=None):
    """Reserva con una línea insertada como lo hace el código anterior: sin precio. `at` fija el reloj de la sesión (`datetime_created`)."""
    cnx = db_connection()
    try:
        cursor = cnx.cursor()
        if at:
            cursor.execute('SET timestamp = UNIX_TIMESTAMP(%s)', (at,))
        start = datetime.datetime.now().replace(microsecond=0) + datetime.timedelta(days=3)
        cursor.execute("INSERT INTO booking (datetime_init, datetime_end, client_name, status_id, uuid_log) VALUES (%s, %s, 'Cliente', 2, 'price-test')",
                       (start, start + datetime.timedelta(minutes=30)))
        booking_id = cursor.lastrowid
        cursor.execute('INSERT INTO service_booking (service_id, booking_id) VALUES (%s, %s)', (service_id, booking_id))
        return cursor.lastrowid
    finally:
        cnx.close()


def price_of(line_id):
    return db_query('SELECT price FROM service_booking WHERE id = %s', (line_id,))[0][0]


def test_the_trigger_stores_the_current_price_when_the_insert_does_not_send_it(seeded):
    run_file(M1)
    run_file(M1)  # idempotente

    before = insert_line(1)
    db_execute('UPDATE service SET price = 25 WHERE id = 1')
    after = insert_line(1)

    assert price_of(before) == 20
    assert price_of(after) == 25
    dates = db_query('SELECT datetime_created, datetime_updated FROM service_booking WHERE id = %s', (after,))[0]
    assert all(dates), 'el disparador debe seguir poniendo las fechas'


def test_the_backfill_gives_each_old_line_the_price_it_had_when_it_was_created(seeded):
    senior_old = insert_line(12, at='2027-01-01 12:00:00')
    senior_new = insert_line(12, at='2027-01-01 18:00:00')
    cut_old = insert_line(1, at='2027-01-01 16:50:00')
    cut_new = insert_line(1, at='2027-01-01 16:55:00')
    db_execute("UPDATE service_booking SET price = NULL WHERE booking_id IN (SELECT id FROM booking WHERE uuid_log = 'price-test')")

    run_file(M2)

    assert [price_of(i) for i in (senior_old, senior_new, cut_old, cut_new)] == [14, 15, 17, 20]

    db_execute('UPDATE service SET price = 99 WHERE id IN (1, 12)')
    run_file(M2)  # reaplicarla no reescribe lo ya relleno
    assert [price_of(i) for i in (senior_old, senior_new, cut_old, cut_new)] == [14, 15, 17, 20]
