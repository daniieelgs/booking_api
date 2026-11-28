"""Esquema de datos de los recordatorios (F1.2): modelos, valores por defecto, UNIQUE e índices, y que el DDL versionado
de docs/migrations/ coincide con los modelos. SQLite en memoria; la ejecución real del DDL en MariaDB es del nivel de
servicios/despliegue."""
import datetime
import re
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from db import db
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_settings import LocalSettingsModel
from models.reminder import REMINDER_PENDING, ReminderModel
from models.reminder_enrollment import ReminderEnrollmentModel
from tests.unit.db_support import DbTestCase

MIGRATIONS = Path(__file__).resolve().parents[2] / 'docs' / 'migrations'
NOW = datetime.datetime(2030, 6, 1, 10, 0)
NEW_TABLES = ('client', 'reminder', 'reminder_enrollment', 'blocked_email', 'blocked_phone')
NEW_BOOKING_COLUMNS = {'client_id', 'reminder_opt_in', 'reminder_opt_in_at', 'reminder_opt_in_text_version'}
NEW_SETTINGS_COLUMNS = {'reminder_enabled', 'reminder_activated_at', 'reminder_channel', 'reminder_rollout_mode',
                        'reminder_rollout_percent', 'reminder_hours_before', 'reminder_quiet_start',
                        'reminder_quiet_end', 'reminder_min_minutes', 'reminder_buttons'}


def stamps(**fields):
    return dict(datetime_created=NOW, datetime_updated=NOW, **fields)


class ReminderSchemaTestCase(DbTestCase):

    def seed(self):
        super().seed()
        db.session.add(LocalModel(id='a' * 32, name='L', tlf='600000000', email='l@example.com',
                                  location='Europe/Madrid', password='x'))
        db.session.add(LocalModel(id='b' * 32, name='L2', tlf='600000001', email='l2@example.com',
                                  location='Europe/Madrid', password='x'))
        db.session.commit()
        self.local_id = 'a' * 32

    def booking(self, **overrides):
        data = dict(datetime_init=datetime.datetime(2030, 6, 11, 12, 0), datetime_end=datetime.datetime(2030, 6, 11, 13, 0),
                    status_id=2, datetime_created=NOW, datetime_updated=NOW)
        data.update(overrides)
        booking = BookingModel(**data)
        db.session.add(booking)
        db.session.commit()
        return booking


class TestTablesAndColumns(ReminderSchemaTestCase):

    def test_new_tables_exist(self):
        tables = set(inspect(db.engine).get_table_names())

        self.assertTrue(set(NEW_TABLES) <= tables)

    def test_booking_has_the_new_columns_and_indexes(self):
        inspector = inspect(db.engine)
        columns = {c['name'] for c in inspector.get_columns('booking')}
        indexes = {i['name']: i['column_names'] for i in inspector.get_indexes('booking')}

        self.assertTrue(NEW_BOOKING_COLUMNS <= columns)
        self.assertEqual(indexes['ix_booking_status_datetime_init'], ['status_id', 'datetime_init'])
        self.assertEqual(indexes['ix_booking_client_id'], ['client_id'])

    def test_local_settings_has_the_new_columns(self):
        columns = {c['name'] for c in inspect(db.engine).get_columns('local_settings')}

        self.assertTrue(NEW_SETTINGS_COLUMNS <= columns)

    def test_reminder_indexes(self):
        indexes = {i['name']: i['column_names'] for i in inspect(db.engine).get_indexes('reminder')}

        self.assertEqual(indexes['ix_reminder_status_next_attempt'], ['status', 'next_attempt_at'])
        self.assertEqual(indexes['ix_reminder_local_status'], ['local_id', 'status'])

    def test_client_index(self):
        indexes = {i['name']: i['column_names'] for i in inspect(db.engine).get_indexes('client')}

        self.assertEqual(indexes['ix_client_local_last_booking'], ['local_id', 'last_booking_at'])


class TestDefaults(ReminderSchemaTestCase):

    def test_booking_created_without_the_field_is_not_opted_in(self):
        booking = self.booking()

        self.assertIs(booking.reminder_opt_in, False)
        self.assertIsNone(booking.client_id)
        self.assertIsNone(booking.reminder_opt_in_at)

    def test_booking_inserted_by_old_code_gets_opt_in_false_from_the_database(self):
        # el código antiguo (otro servidor) inserta sin las columnas nuevas: el DEFAULT de la BD debe cubrirlas
        db.session.execute(text(
            "INSERT INTO booking (datetime_init, datetime_end, status_id, datetime_created, datetime_updated, "
            "email_confirm, email_confirmed, email_cancelled, email_updated) "
            "VALUES ('2030-06-11 12:00:00', '2030-06-11 13:00:00', 2, '2030-06-01 10:00:00', '2030-06-01 10:00:00', "
            "0, 0, 0, 0)"))
        db.session.commit()

        value = db.session.execute(text('SELECT reminder_opt_in FROM booking')).scalar()

        self.assertEqual(value, 0)

    def test_local_settings_is_born_switched_off_with_safe_defaults(self):
        db.session.add(LocalSettingsModel(local_id=self.local_id, datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()

        s = LocalSettingsModel.query.one()

        self.assertIs(s.reminder_enabled, False)
        self.assertIsNone(s.reminder_activated_at)
        self.assertEqual((s.reminder_channel, s.reminder_rollout_mode, s.reminder_rollout_percent),
                         ('email', 'allowlist', 0))
        self.assertEqual((s.reminder_hours_before, s.reminder_min_minutes, s.reminder_buttons), (24, 60, 'cancel'))
        self.assertEqual((s.reminder_quiet_start, s.reminder_quiet_end), (datetime.time(21, 0), datetime.time(8, 0)))

    def test_local_settings_inserted_by_old_code_gets_database_defaults(self):
        db.session.execute(text(
            "INSERT INTO local_settings (local_id, datetime_created, datetime_updated) "
            "VALUES (:l, '2030-06-01 10:00:00', '2030-06-01 10:00:00')"), {'l': self.local_id})
        db.session.commit()

        row = db.session.execute(text(
            'SELECT reminder_enabled, reminder_channel, reminder_hours_before FROM local_settings')).one()

        self.assertEqual(tuple(row), (0, 'email', 24))

    def test_quiet_hours_can_be_set_to_null(self):
        # NULL = "sin franja": el dueño lo pone a mano en la BD (el ORM trata None como "usa el DEFAULT de la BD")
        db.session.add(LocalSettingsModel(local_id=self.local_id, datetime_created=NOW, datetime_updated=NOW))
        db.session.commit()
        db.session.execute(text('UPDATE local_settings SET reminder_quiet_start = NULL, reminder_quiet_end = NULL'))
        db.session.commit()

        s = LocalSettingsModel.query.one()
        db.session.refresh(s)

        self.assertIsNone(s.reminder_quiet_start)
        self.assertIsNone(s.reminder_quiet_end)

    def test_reminder_row_defaults(self):
        booking = self.booking()
        db.session.add(ReminderModel(booking_id=booking.id, local_id=self.local_id, channel='email',
                                     appointment_start=booking.datetime_init, **stamps()))
        db.session.commit()

        reminder = ReminderModel.query.one()

        self.assertEqual((reminder.status, reminder.attempts), (REMINDER_PENDING, 0))
        self.assertIsNone(reminder.sent_at)

    def test_client_counters_default_to_zero_and_opt_in_to_no_answer(self):
        db.session.add(ClientModel(local_id=self.local_id, phone_norm='34600000000', **stamps()))
        db.session.commit()

        client = ClientModel.query.one()

        self.assertIsNone(client.reminder_opt_in)
        self.assertEqual((client.bookings_12m, client.active_months_12m), (0, 0))


class TestUniqueConstraints(ReminderSchemaTestCase):

    def add_commit(self, *models):
        db.session.add_all(models)
        db.session.commit()

    def test_one_reminder_per_booking_and_appointment_start(self):
        booking = self.booking()
        make = lambda channel: ReminderModel(booking_id=booking.id, local_id=self.local_id, channel=channel,
                                             appointment_start=booking.datetime_init, **stamps())
        self.add_commit(make('email'))

        with self.assertRaises(IntegrityError):
            self.add_commit(make('whatsapp'))  # otro canal, misma reserva y hora: tampoco
        db.session.rollback()

    def test_same_booking_with_another_appointment_start_gets_its_own_reminder(self):
        booking = self.booking()
        for start in (datetime.datetime(2030, 6, 11, 12, 0), datetime.datetime(2030, 6, 11, 16, 0)):
            self.add_commit(ReminderModel(booking_id=booking.id, local_id=self.local_id, channel='email',
                                          appointment_start=start, **stamps()))

        self.assertEqual(ReminderModel.query.count(), 2)

    def test_client_is_unique_per_local_and_phone(self):
        self.add_commit(ClientModel(local_id=self.local_id, phone_norm='34600000000', **stamps()))
        self.add_commit(ClientModel(local_id='b' * 32, phone_norm='34600000000', **stamps()))  # otro local: vale

        with self.assertRaises(IntegrityError):
            self.add_commit(ClientModel(local_id=self.local_id, phone_norm='34600000000', **stamps()))
        db.session.rollback()

    def test_one_enrollment_per_client_and_channel(self):
        client = ClientModel(local_id=self.local_id, phone_norm='34600000000', **stamps())
        self.add_commit(client)
        enroll = lambda channel: ReminderEnrollmentModel(client_id=client.id, channel=channel, source='allowlist',
                                                         enrolled_at=NOW, **stamps())
        self.add_commit(enroll('email'), enroll('whatsapp'))

        with self.assertRaises(IntegrityError):
            self.add_commit(enroll('email'))
        db.session.rollback()

    def test_blocked_email_is_unique_per_local(self):
        make = lambda local: BlockedEmailModel(local_id=local, email_norm='a@example.com', source='staff',
                                               blocked_at=NOW, **stamps())
        self.add_commit(make(self.local_id), make('b' * 32))

        with self.assertRaises(IntegrityError):
            self.add_commit(make(self.local_id))
        db.session.rollback()

    def test_blocked_phone_is_unique_per_local(self):
        make = lambda local: BlockedPhoneModel(local_id=local, phone_norm='34600000000', source='staff',
                                               blocked_at=NOW, **stamps())
        self.add_commit(make(self.local_id), make('b' * 32))

        with self.assertRaises(IntegrityError):
            self.add_commit(make(self.local_id))
        db.session.rollback()

    def test_blocking_an_email_does_not_block_a_phone(self):
        self.add_commit(BlockedEmailModel(local_id=self.local_id, email_norm='a@example.com', source='staff',
                                          blocked_at=NOW, **stamps()))

        self.assertEqual(BlockedPhoneModel.query.count(), 0)


def sql_files():
    return sorted(MIGRATIONS.glob('reminders-M*.sql'))


def strip_comments(sql):
    return re.sub(r'--[^\n]*', '', sql)


def created_tables(sql):
    """{tabla: (columnas, nombres de UNIQUE, nombres de índice KEY)} de los CREATE TABLE del SQL."""
    found = {}
    for name, body in re.findall(r'CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);', sql, re.S):
        columns = {m.group(1) for m in re.finditer(r'^\s+(\w+) [A-Z]', body, re.M)
                   if m.group(1) not in ('PRIMARY', 'CONSTRAINT', 'KEY', 'FOREIGN')}
        uniques = set(re.findall(r'CONSTRAINT (\w+) UNIQUE', body))
        keys = set(re.findall(r'^\s+KEY (\w+)', body, re.M))
        found[name] = (columns, uniques, keys)
    return found


def added_columns(sql, table):
    out = set()
    for block in re.findall(r'ALTER TABLE %s\b(.*?);' % table, sql, re.S):
        out.update(re.findall(r'ADD COLUMN IF NOT EXISTS (\w+)', block))
    return out


class TestVersionedDdlMatchesModels(ReminderSchemaTestCase):

    def setUp(self):
        super().setUp()
        self.sql = strip_comments('\n'.join(f.read_text(encoding='utf-8') for f in sql_files()))

    def test_the_four_revisions_exist(self):
        names = [f.name for f in sql_files()]

        self.assertEqual(len(names), 4)
        self.assertTrue(all(any(n.startswith('reminders-M%d-' % i) for n in names) for i in range(1, 5)))

    def test_every_new_table_is_created_with_the_same_columns_as_its_model(self):
        created = created_tables(self.sql)

        for table in NEW_TABLES:
            model_columns = {c['name'] for c in inspect(db.engine).get_columns(table)}
            self.assertEqual(created[table][0], model_columns, table)

    def test_unique_constraints_and_indexes_match_the_models(self):
        created = created_tables(self.sql)
        inspector = inspect(db.engine)

        for table in NEW_TABLES:
            model_uniques = {u['name'] for u in inspector.get_unique_constraints(table)}
            model_indexes = {i['name'] for i in inspector.get_indexes(table) if not i['unique']}
            self.assertEqual(created[table][1], model_uniques, table)
            self.assertEqual(created[table][2], model_indexes, table)

    def test_booking_and_local_settings_alters_add_exactly_the_model_columns(self):
        self.assertEqual(added_columns(self.sql, 'booking'), NEW_BOOKING_COLUMNS)
        self.assertEqual(added_columns(self.sql, 'local_settings'), NEW_SETTINGS_COLUMNS)

    def test_booking_indexes_and_foreign_key_are_in_the_ddl(self):
        self.assertIn('ix_booking_status_datetime_init (status_id, datetime_init)', self.sql)
        self.assertIn('FOREIGN KEY (client_id) REFERENCES client (id)', self.sql)

    def test_opt_in_is_not_null_default_zero_in_the_ddl(self):
        self.assertIn('reminder_opt_in BOOLEAN NOT NULL DEFAULT 0', self.sql)

    def test_local_is_created_switched_off_in_the_ddl(self):
        self.assertIn('reminder_enabled BOOLEAN NOT NULL DEFAULT 0', self.sql)

    def test_ddl_is_additive_only(self):
        forbidden = re.compile(r'\b(DROP|TRUNCATE|UPDATE)\b|(?<!ON )\bDELETE\b', re.I)  # ON DELETE CASCADE vale

        self.assertIsNone(forbidden.search(self.sql))

    def test_local_id_columns_match_the_production_char_32_type(self):
        for match in re.finditer(r'local_id (\w+\(\d+\))', self.sql):
            self.assertEqual(match.group(1), 'CHAR(32)')
