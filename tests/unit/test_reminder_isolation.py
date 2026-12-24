"""Aislamiento del sistema de recordatorios (F1.12) sin Docker: el calendario de cada beat, el compose (qué cola consume cada worker, el
fichero de estado de cada beat, recursos y pool de BD) y el pool de BD configurable. El nivel de servicios, con Redis y workers reales,
está en `tests/integration/services/test_reminder_isolation.py`."""
import importlib.util
import re
import unittest
from pathlib import Path
from unittest import mock

import app as app_module
from celery_app import tasks
from helpers import ReminderSweep as sweep
from tests.config_test import config_test

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ('docker/docker-compose.yml', 'docker/docker-compose.prod.yml')


def services(path):
    """`{servicio: texto del bloque}` del compose (sin librería YAML: solo se necesitan líneas del bloque de cada servicio)."""
    text = (ROOT / path).read_text(encoding='utf-8')
    block = re.search(r'^services:\n(.*?)^volumes:', text, re.S | re.M).group(1)
    parts = re.split(r'^  ([a-z][\w-]*):\n', block, flags=re.M)
    return {name: body for name, body in zip(parts[1::2], parts[2::2])}


def command(body):
    return re.search(r'^    command: (.*)$', body, re.M).group(1)


def shared_schedule(**patches):
    with mock.patch.multiple('globals', **patches):
        created = app_module.create_app(config_test)
    return created.config['CELERY']['beat_schedule']


def reminders_beat_schedule(enabled):
    """Calendario que dejaría `make_celery_reminders.py` (se ejecuta sin contaminar la app de Celery compartida del proceso de tests)."""
    spec = importlib.util.spec_from_file_location('make_celery_reminders_test', ROOT / 'make_celery_reminders.py')
    module = importlib.util.module_from_spec(spec)
    conf = app_module.app.extensions['celery'].conf
    previous = conf.beat_schedule
    try:
        with mock.patch('globals.REMINDER_ENABLED', enabled):
            spec.loader.exec_module(module)
            return dict(module.celery.conf.beat_schedule)
    finally:
        conf.beat_schedule = previous


class TestBeatSchedules(unittest.TestCase):

    def test_the_shared_beat_has_only_the_daily_task_even_with_reminders_on(self):
        for enabled in (True, False):
            schedule = shared_schedule(REMINDER_ENABLED=enabled)

            self.assertEqual({entry['task'] for entry in schedule.values()},
                             {'celery_app.tasks.daily_worker', 'celery_app.tasks.purge_expired', 'celery_app.tasks.sync_public_files'})

    def test_the_reminders_beat_schedules_only_the_sweep_on_its_queue(self):
        with mock.patch('globals.REMINDER_SWEEP_MINUTES', 7), mock.patch('globals.REMINDER_QUEUE', 'reminders'):
            schedule = reminders_beat_schedule(True)

        self.assertEqual(list(schedule), ['reminder-sweep'])
        entry = schedule['reminder-sweep']
        self.assertEqual((entry['task'], entry['schedule'], entry['options']),
                         ('celery_app.tasks.reminder_sweep', 420.0, {'queue': 'reminders'}))

    def test_with_the_system_off_the_reminders_beat_starts_with_an_empty_schedule(self):
        self.assertEqual(reminders_beat_schedule(False), {})

    def test_the_two_beats_never_share_a_task(self):
        shared = {entry['task'] for entry in shared_schedule(REMINDER_ENABLED=True).values()}
        own = {entry['task'] for entry in reminders_beat_schedule(True).values()}

        self.assertEqual(shared & own, set())

    def test_the_reminder_tasks_are_routed_to_their_own_queue(self):
        self.assertEqual((tasks.send_reminder_task.queue, tasks.reminder_sweep.queue), ('reminders', 'reminders'))
        self.assertEqual(tasks.reminder_sweep.name, sweep.SWEEP_TASK)


class TestCompose(unittest.TestCase):

    def test_each_worker_consumes_only_its_own_queues_and_has_its_own_node_name(self):
        for path in COMPOSE_FILES:
            with self.subTest(path=path):
                found = services(path)

                self.assertIn('-Q priority,default', command(found['worker']))
                self.assertNotIn('reminders', command(found['worker']))
                own = command(found['reminder-worker'])
                self.assertIn('-Q reminders', own)
                self.assertNotIn('priority', own)
                self.assertIn('-n reminders@%h', own)

    def test_the_reminders_containers_are_limited(self):
        for path in COMPOSE_FILES:
            with self.subTest(path=path):
                worker, beat = services(path)['reminder-worker'], services(path)['reminder-beat']

                self.assertRegex(command(worker), r'--concurrency=[1-2]\b')
                self.assertIn('--max-memory-per-child=', command(worker))
                self.assertIn('--prefetch-multiplier=1', command(worker))
                for body in (worker, beat):
                    self.assertRegex(body, r'DB_POOL_SIZE=[1-2]\b')
                    self.assertRegex(body, r'DB_MAX_OVERFLOW=[0-1]\b')
                    self.assertRegex(body, r'mem_limit: \d+m')
                    self.assertRegex(body, r'cpus: 0\.\d+')

    def test_the_reminders_beat_uses_its_own_entrypoint_and_state_files(self):
        for path in COMPOSE_FILES:
            with self.subTest(path=path):
                found = services(path)
                own, shared = command(found['reminder-beat']), command(found['beat'])

                self.assertIn('-A make_celery_reminders.celery beat', own)
                self.assertRegex(own, r'-s /tmp/\S+')  # no comparte `celerybeat-schedule` de /app con el beat de siempre
                self.assertRegex(own, r'--pidfile=/tmp/\S+')
                self.assertIn('-A make_celery.celery beat', shared)
                self.assertNotIn('-s ', shared)

    def test_the_existing_services_are_unchanged(self):
        for path in COMPOSE_FILES:
            with self.subTest(path=path):
                found = services(path)

                self.assertEqual(command(found['worker']), 'celery -A make_celery.celery worker --loglevel=info -Q priority,default')
                self.assertEqual(command(found['beat']), 'celery -A make_celery.celery beat --loglevel=info')

    def test_production_restarts_and_heals_the_reminders_worker_like_the_main_one(self):
        body = services('docker/docker-compose.prod.yml')['reminder-worker']

        self.assertIn('restart: always', body)
        self.assertIn('autoheal=true', body)
        self.assertIn('scripts/celery_ping.py reminders@$$HOSTNAME', body)  # su propio nodo: el ping del worker de emails no vale
        self.assertNotIn('inspect ping', body)  # el ping que construye la app entera tardaba casi el timeout (#179)
        self.assertIn('user: "1000:1000"', body)

    def test_the_node_name_in_the_compose_matches_the_prefix_health_ignores(self):
        import globals as app_globals
        self.assertEqual(app_globals.DEFAULT_REMINDER_WORKER_NAME, 'reminders')
        for path in COMPOSE_FILES:
            self.assertIn('-n %s@%%h' % app_globals.DEFAULT_REMINDER_WORKER_NAME, command(services(path)['reminder-worker']))


class TestDatabasePool(unittest.TestCase):

    @staticmethod
    def options(**patches):
        with mock.patch.multiple('app', **patches):
            return app_module.create_app(config_test).config['SQLALCHEMY_ENGINE_OPTIONS']

    def test_without_the_variables_nothing_changes(self):
        self.assertEqual(self.options(DB_POOL_SIZE=None, DB_MAX_OVERFLOW=None), {'pool_pre_ping': True})

    def test_the_reminder_processes_get_a_small_pool(self):
        self.assertEqual(self.options(DB_POOL_SIZE=2, DB_MAX_OVERFLOW=1),
                         {'pool_pre_ping': True, 'pool_size': 2, 'max_overflow': 1})

    def test_zero_overflow_is_respected(self):
        self.assertEqual(self.options(DB_POOL_SIZE=1, DB_MAX_OVERFLOW=0)['max_overflow'], 0)
