"""Desactivar y eliminar un servicio contra MariaDB real: SQLite no comprueba las claves foráneas de `service_booking`."""
import datetime
import json

import pytest

from tests.config_test import getUrl
from tests.configure_local_base import configure
from tests.integration.services.config_integration import (build_app, db_execute, db_query, delete_test_locals, mint_admin_token,
                                                           remove_public_folders)

pytestmark = pytest.mark.services


def _assert_equal(a, b):
    assert a == b, f'{a!r} != {b!r}'


@pytest.fixture(scope='module')
def app():
    return build_app()


@pytest.fixture
def local(app):
    delete_test_locals()
    seeded = configure(app.test_client(), mint_admin_token(), lambda a, b, *args: _assert_equal(a, b))
    yield seeded
    delete_test_locals(seeded.locals)
    remove_public_folders(seeded.locals)


def test_deactivated_service_is_kept_by_its_booking_and_deleted_once_it_is_over(app, local):
    client = app.test_client()
    service, worker, local_id = local.services[0], local.workers[0], local.local['id']
    owner = {'Authorization': f'Bearer {local.refresh_token}'}
    fresh = {'Authorization': f'Bearer {local.access_token}'}
    day = (datetime.datetime.now() + datetime.timedelta(days=2)).strftime('%Y-%m-%d')
    booking = {'client_name': 'Client Test', 'client_tlf': '123456789', 'client_email': 'client@example.com',
               'datetime_init': f"{day} {local.timetable[0]['opening_time']}", 'services_ids': [service['id']], 'worker_id': worker['id']}

    created = client.post(getUrl('booking', 'local', local_id), data=json.dumps(booking), content_type='application/json')
    assert created.status_code == 201, created.json
    booking_id = created.json['booking']['id']

    updated = client.put(getUrl('service', service['id']), headers=owner, content_type='application/json',
                         data=json.dumps({'name': service['name'], 'duration': service['duration'], 'price': service['price'],
                                          'work_group': service['work_group'], 'active': False}))
    assert updated.status_code == 200, updated.json
    assert db_query('SELECT active FROM service WHERE id = %s', (service['id'],)) == [(0,)]

    listed = client.get(getUrl('service', 'local', local_id)).json['services']
    assert service['id'] not in [s['id'] for s in listed]
    rejected = client.post(getUrl('booking', 'local', local_id), data=json.dumps(booking), content_type='application/json')
    assert rejected.status_code == 404, rejected.json

    assert client.delete(getUrl('service', service['id']), headers=fresh).status_code == 409

    db_execute('UPDATE booking SET datetime_init = datetime_init - INTERVAL 10 DAY, datetime_end = datetime_end - INTERVAL 10 DAY '
               'WHERE id = %s', (booking_id,))
    deleted = client.delete(getUrl('service', service['id']), headers=fresh)

    assert deleted.status_code == 204, deleted.data
    assert db_query('SELECT COUNT(*) FROM service WHERE id = %s', (service['id'],)) == [(0,)]
    assert db_query('SELECT COUNT(*) FROM service_booking WHERE booking_id = %s', (booking_id,)) == [(0,)]
    assert db_query('SELECT COUNT(*) FROM booking WHERE id = %s', (booking_id,)) == [(1,)]
