"""Infraestructura del almacén (#222) sin Docker: la migración SQL no diverge del esquema, el calendario del beat, el compose (cola y recursos
del worker) y la tarea de Celery."""
import re
import unittest
from pathlib import Path
from unittest import mock

from celery_app import tasks
from helpers import WarehouseEtl
from scripts.warehouse_schema_sql import render
from tests.unit.test_reminder_isolation import COMPOSE_FILES, command, services

ROOT = Path(__file__).resolve().parents[2]


class TestSchemaMigration(unittest.TestCase):

    def test_the_versioned_sql_matches_the_schema(self):
        committed = (ROOT / 'docs/migrations/warehouse-M1-schema.sql').read_text(encoding='utf-8').replace('\r\n', '\n')
        self.assertEqual(committed, render(), 'regenera con: python scripts/warehouse_schema_sql.py --write')

    def test_the_migration_is_idempotent_and_additive(self):
        sql = (ROOT / 'docs/migrations/warehouse-M1-schema.sql').read_text(encoding='utf-8')
        for statement in re.findall(r'^(CREATE (?:TABLE|INDEX)[^\n]*)', sql, re.M):
            self.assertIn('IF NOT EXISTS', statement)
        self.assertNotRegex(sql, r'(?im)^\s*(DROP|ALTER|TRUNCATE)\b(?!.*--)')

    def test_the_booking_index_migration_matches_the_model(self):
        sql = (ROOT / 'docs/migrations/warehouse-M2-booking-indexes.sql').read_text(encoding='utf-8')
        from models.booking import BookingModel
        names = {i.name: [c.name for c in i.columns] for i in BookingModel.__table__.indexes}
        self.assertEqual(names['ix_booking_datetime_updated'], ['datetime_updated', 'id'])
        self.assertEqual(names['ix_booking_worker_datetime_init'], ['worker_id', 'datetime_init'])
        self.assertIn('ix_booking_datetime_updated ON booking (datetime_updated, id)', sql)
        self.assertIn('ix_booking_worker_datetime_init ON booking (worker_id, datetime_init)', sql)


class TestBeatAndTask(unittest.TestCase):

    def test_the_schedule_is_empty_when_off_or_without_uri(self):
        for enabled, uri in ((False, 'sqlite://'), (True, '')):
            with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_ENABLED', enabled), mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_DATABASE_URI', uri):
                self.assertEqual(WarehouseEtl.beat_schedule(), {})

    def test_the_schedule_runs_only_the_etl_on_its_own_queue(self):
        with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_ENABLED', True), mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_DATABASE_URI', 'sqlite://'), \
                mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_ETL_INTERVAL_S', 120), mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_QUEUE', 'warehouse'):
            schedule = WarehouseEtl.beat_schedule()
        self.assertEqual(list(schedule), ['warehouse-etl'])
        self.assertEqual((schedule['warehouse-etl']['task'], schedule['warehouse-etl']['schedule'], schedule['warehouse-etl']['options']),
                         ('celery_app.tasks.warehouse_etl', 120.0, {'queue': 'warehouse'}))

    def test_the_interval_has_a_floor_of_one_minute(self):
        with mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_ENABLED', True), mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_DATABASE_URI', 'sqlite://'), \
                mock.patch.object(WarehouseEtl.g, 'WAREHOUSE_ETL_INTERVAL_S', 1):
            self.assertEqual(WarehouseEtl.beat_schedule()['warehouse-etl']['schedule'], 60.0)

    def test_the_task_name_and_queue_are_the_ones_scheduled(self):
        self.assertEqual((tasks.warehouse_etl.name, tasks.warehouse_etl.queue), (WarehouseEtl.ETL_TASK, 'warehouse'))

    def test_the_task_does_nothing_when_disabled(self):
        with mock.patch.object(tasks, 'WAREHOUSE_ENABLED', False), mock.patch.object(WarehouseEtl, 'run_etl') as run:
            self.assertFalse(tasks.warehouse_etl())
        run.assert_not_called()

    def test_the_shared_beat_never_schedules_the_etl(self):
        import app as app_module
        from tests.config_test import config_test
        with mock.patch.multiple('globals', WAREHOUSE_ENABLED=True, WAREHOUSE_DATABASE_URI='sqlite://'):
            created = app_module.create_app(config_test)
        self.assertNotIn('warehouse_etl', {e['task'].rsplit('.', 1)[-1] for e in created.config['CELERY']['beat_schedule'].values()})


class TestCompose(unittest.TestCase):

    def test_the_worker_has_its_own_queue_and_the_main_worker_does_not_consume_it(self):
        for path in COMPOSE_FILES:
            svc = services(path)
            self.assertIn('-Q warehouse', command(svc['warehouse-worker']))
            self.assertIn('make_celery_warehouse.celery beat', command(svc['warehouse-beat']))
            for name, body in svc.items():
                if name not in ('warehouse-worker', 'warehouse-beat') and 'celery' in body and ' worker ' in body:
                    self.assertNotIn('warehouse', command(body), f'{name} consume la cola del almacén')

    def test_resources_and_db_pool_are_bounded(self):
        for path in COMPOSE_FILES:
            svc = services(path)
            self.assertIn('DB_POOL_SIZE=2', svc['warehouse-worker'])
            self.assertIn('mem_limit: 768m', svc['warehouse-worker'])
            self.assertIn('DB_POOL_SIZE=1', svc['warehouse-beat'])
            self.assertIn('-s /tmp/celerybeat-warehouse-schedule', command(svc['warehouse-beat']))
