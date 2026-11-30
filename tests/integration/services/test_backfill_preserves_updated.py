"""El relleno de clientes con los triggers de MariaDB real (#169): `before_update_booking` reescribe `datetime_updated` con `NOW()` en cada `UPDATE`,
y el relleno tiene que dejarlo intacto (`SET STATEMENT timestamp=...`). Con SQLite no hay triggers, por eso esto solo se ve aquí.

Las reservas de prueba se crean con fechas antiguas usando la misma técnica sobre el `INSERT` (el trigger de inserción también usa `NOW()`)."""
import datetime
from unittest import mock

import pytest

from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals, mint_admin_token,
                                                           remove_public_folders)

pytestmark = pytest.mark.services

TAG = 'backfill-updated-test'


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def local(app):
    delete_test_locals()
    db_execute('DELETE FROM booking WHERE uuid_log = %s', (TAG,))
    seeded = configure(app.test_client(), mint_admin_token(), lambda a, b, *args: None, booking_timeout=-1, set_local_settings=False)
    yield seeded
    db_execute('DELETE FROM booking WHERE uuid_log = %s', (TAG,))
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def epoch(moment):
    from helpers import ClientBackfill
    return ClientBackfill._epoch(moment)


def insert_old(worker_id, phone, moment, tag=TAG):
    """Inserta una reserva cuyo `datetime_created` y `datetime_updated` los fija el trigger a `moment` (hora de reloj del servidor de BD)."""
    db_execute(f"SET STATEMENT timestamp={epoch(moment)} FOR INSERT INTO booking (datetime_init, datetime_end, status_id, worker_id, client_tlf, "
               "client_email, uuid_log, datetime_created, datetime_updated) VALUES (%s, %s, 4, %s, %s, 'a@example.com', %s, NOW(), NOW())",
               (moment + datetime.timedelta(days=1), moment + datetime.timedelta(days=1, hours=1), worker_id, phone, tag))


def snapshot():
    return db_query('SELECT id, datetime_created, datetime_updated, client_id FROM booking WHERE uuid_log = %s ORDER BY id', (TAG,))


MOMENTS = [datetime.datetime(2024, 1, 9, 9, 39, 40), datetime.datetime(2026, 7, 15, 18, 30, 5),
           datetime.datetime(2025, 10, 26, 2, 30, 0),  # hora repetida al acabar el horario de verano
           datetime.datetime(2025, 3, 30, 3, 15, 0),  # justo después del cambio de primavera
           datetime.datetime(2026, 1, 2, 12, 0, 0), datetime.datetime(2026, 1, 2, 12, 0, 0)]  # dos con el mismo segundo


def seed(local):
    worker = local.workers[0]['id']
    phones = ['600000001', '600000001', '600000002', '600000003', '600000004', '600000004']
    for phone, moment in zip(phones, MOMENTS):
        insert_old(worker, phone, moment)
    return worker


def test_a_plain_update_does_rewrite_datetime_updated_which_is_what_the_backfill_must_avoid(local):
    insert_old(local.workers[0]['id'], None, MOMENTS[0])
    ((created, before),) = db_query('SELECT datetime_created, datetime_updated FROM booking WHERE uuid_log = %s', (TAG,))
    assert (created, before) == (MOMENTS[0], MOMENTS[0])  # el INSERT con SET STATEMENT dejó las fechas antiguas

    db_execute("UPDATE booking SET comment = 'x' WHERE uuid_log = %s", (TAG,))

    ((created_after, updated_after),) = db_query('SELECT datetime_created, datetime_updated FROM booking WHERE uuid_log = %s', (TAG,))
    assert created_after == MOMENTS[0]  # datetime_created lo protege el trigger
    assert updated_after > datetime.datetime(2026, 11, 1)  # control: sin la técnica, el trigger sí reescribe datetime_updated


def test_the_backfill_links_the_bookings_and_leaves_both_dates_untouched(app, local):
    from helpers.ClientBackfill import backfill_clients
    seed(local)
    before = snapshot()
    assert all(row[3] is None for row in before)

    with app.app_context():
        summary = backfill_clients(pause_seconds=0, local_id=local.local['id'])

    after = snapshot()
    assert (summary.linked, summary.updated_not_preserved) == (6, 0), summary
    assert all(row[3] is not None for row in after)  # todas enlazadas
    assert [(r[0], r[1], r[2]) for r in after] == [(r[0], r[1], r[2]) for r in before]  # created y updated idénticos, una a una
    assert [r[2] for r in after] == MOMENTS
    assert len({row[3] for row in after}) == 4  # 4 teléfonos distintos = 4 clientes; los repetidos comparten cliente


def test_a_second_run_changes_nothing(app, local):
    from helpers.ClientBackfill import backfill_clients
    seed(local)
    with app.app_context():
        backfill_clients(pause_seconds=0, local_id=local.local['id'])
        first = snapshot()
        summary = backfill_clients(pause_seconds=0, local_id=local.local['id'])

    assert (summary.linked, summary.clients_created) == (0, 0)
    assert snapshot() == first


def test_many_bookings_in_several_batches_keep_their_dates(app, local):
    from helpers.ClientBackfill import backfill_clients
    worker = local.workers[0]['id']
    for i in range(40):
        insert_old(worker, '6001%05d' % (i % 7), datetime.datetime(2025, 5, 1, 8, 0, 0) + datetime.timedelta(minutes=17 * i))
    before = snapshot()

    with app.app_context():
        summary = backfill_clients(batch_size=7, pause_seconds=0, local_id=local.local['id'])

    after = snapshot()
    assert (summary.linked, summary.batches >= 6) == (40, True)
    assert [(r[0], r[1], r[2]) for r in after] == [(r[0], r[1], r[2]) for r in before]


def test_if_the_dates_ever_changed_the_check_reverts_the_batch_and_aborts(app, local):
    from helpers import ClientBackfill as cb
    seed(local)
    before = snapshot()
    real_epoch = cb._epoch  # la guardo antes de parchearla: el sustituto no puede llamarse a sí mismo

    with app.app_context(), mock.patch.object(cb, '_epoch', lambda moment: real_epoch(moment) + 3600):  # época equivocada: el trigger escribiría otra hora
        with pytest.raises(RuntimeError, match='datetime_updated'):
            cb.backfill_clients(pause_seconds=0, local_id=local.local['id'])

    after = snapshot()
    assert [r[3] for r in after] == [None] * 6  # el lote se revirtió: ninguna reserva quedó enlazada
    assert [(r[0], r[1], r[2]) for r in after] == [(r[0], r[1], r[2]) for r in before]  # y la fecha dañada también se deshizo
