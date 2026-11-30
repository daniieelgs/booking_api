"""Esquema de datos de los recordatorios (F1.2): modelos, valores por defecto, UNIQUE, CHECK e índices, principios de
diseño (sin NULL ni datos repetidos) y que el DDL versionado de docs/migrations/ coincide con los modelos. SQLite en
memoria; la ejecución real del DDL en MariaDB es del despliegue (ver docs/migrations/README.md)."""
import datetime
import re
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from db import db
from helpers import ReminderController as rc
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import (LocalReminderActivationModel, LocalReminderQuietHoursModel,
                                            LocalReminderSettingsModel)
from models.local_reminder_settings import DEFAULT_CONSENT_TEXT
from models.reminder import (REMINDER_PENDING, REMINDER_SENT, REMINDER_STATUSES, REMINDER_TERMINAL_SKIPPED,
                             ReminderModel)
from models.reminder_catalog import REMINDER_CHANNELS, ReminderChannelModel, ReminderStatusModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from tests.unit.db_support import DbTestCase

MIGRATIONS = Path(__file__).resolve().parents[2] / 'docs' / 'migrations'
NOW = datetime.datetime(2030, 6, 1, 10, 0)
LATER = datetime.datetime(2030, 6, 10, 12, 0)
NEW_TABLES = ('reminder_channel', 'reminder_status', 'client', 'reminder_consent', 'reminder', 'reminder_enrollment', 'blocked_email', 'blocked_phone',
              'local_reminder_excluded_phone', 'local_reminder_settings', 'local_reminder_quiet_hours', 'local_reminder_activation')
# Única columna que puede ser NULL en todo lo nuevo: una reserva sin teléfono utilizable no tiene cliente.
ALLOWED_NULLABLE = {('booking', 'client_id')}


def stamps(**fields):
    return dict(datetime_created=NOW, datetime_updated=NOW, **fields)


class ReminderSchemaTestCase(DbTestCase):

    def seed(self):
        super().seed()
        for letter, email in (('a', 'l@example.com'), ('b', 'l2@example.com')):
            db.session.add(LocalModel(id=letter * 32, name='L', tlf='600000000', email=email,
                                      location='Europe/Madrid', password='x'))
        db.session.commit()
        db.session.execute(text('PRAGMA foreign_keys = ON'))  # SQLite no las aplica por defecto; MariaDB sí
        self.local_id = 'a' * 32

    def booking(self, **overrides):
        data = dict(datetime_init=datetime.datetime(2030, 6, 11, 12, 0),
                    datetime_end=datetime.datetime(2030, 6, 11, 13, 0), status_id=2, datetime_created=NOW,
                    datetime_updated=NOW)
        data.update(overrides)
        booking = BookingModel(**data)
        db.session.add(booking)
        db.session.commit()
        return booking

    def add_commit(self, *models):
        db.session.add_all(models)
        db.session.commit()

    def assert_rejected(self, *models):
        with self.assertRaises(IntegrityError):
            self.add_commit(*models)
        db.session.rollback()

    def reminder(self, booking, **overrides):
        data = dict(booking_id=booking.id, appointment_start=booking.datetime_init, channel='email',
                    next_attempt_at=LATER, **stamps())
        data.update(overrides)
        return ReminderModel(**data)


class TestTablesAndColumns(ReminderSchemaTestCase):

    def test_new_tables_exist(self):
        self.assertTrue(set(NEW_TABLES) <= set(inspect(db.engine).get_table_names()))

    def test_booking_only_gains_the_client_reference_and_its_indexes(self):
        inspector = inspect(db.engine)
        columns = {c['name'] for c in inspector.get_columns('booking')}
        indexes = {i['name']: i['column_names'] for i in inspector.get_indexes('booking')}

        self.assertIn('client_id', columns)
        self.assertFalse({c for c in columns if c.startswith('reminder_')})  # el consentimiento va en su tabla
        self.assertEqual(indexes['ix_booking_status_datetime_init'], ['status_id', 'datetime_init'])
        self.assertEqual(indexes['ix_booking_client_id'], ['client_id'])

    def test_local_settings_is_untouched(self):
        columns = {c['name'] for c in inspect(db.engine).get_columns('local_settings')}

        self.assertFalse({c for c in columns if c.startswith('reminder_')})

    def test_reminder_index_for_the_retry_scan(self):
        indexes = {i['name']: i['column_names'] for i in inspect(db.engine).get_indexes('reminder')}

        self.assertEqual(indexes['ix_reminder_status_next_attempt'], ['status', 'next_attempt_at'])


class TestDesignPrinciples(ReminderSchemaTestCase):

    def test_new_tables_have_no_nullable_columns(self):
        inspector = inspect(db.engine)
        nullable = {(t, c['name']) for t in NEW_TABLES for c in inspector.get_columns(t)
                    if c['nullable'] and not c['primary_key']}

        # única excepción (decisión del dueño): NULL = "sin enlace de baja", como cancel_link/update_link de local_settings
        self.assertEqual(nullable, {('local_reminder_settings', 'unsubscribe_link')},
                         'las tablas nuevas no deben tener columnas NULL salvo el enlace opcional')

    def test_the_only_nullable_column_added_to_booking_is_the_client_reference(self):
        nullable = {('booking', c['name']) for c in inspect(db.engine).get_columns('booking')
                    if c['nullable'] and c['name'] == 'client_id'}

        self.assertEqual(nullable, ALLOWED_NULLABLE)

    def test_client_stores_only_the_identity(self):
        columns = {c['name'] for c in inspect(db.engine).get_columns('client')}

        self.assertEqual(columns, {'id', 'local_id', 'phone_norm', 'datetime_created'})

    def test_reminder_stores_nothing_derivable(self):
        columns = {c['name'] for c in inspect(db.engine).get_columns('reminder')}

        # sin local_id/client_id (salen de la reserva), sent_at (es datetime_updated), skip_reason (es el estado)
        # ni last_error (va al log)
        self.assertEqual(columns, {'id', 'booking_id', 'appointment_start', 'channel', 'status', 'attempts',
                                   'next_attempt_at', 'datetime_created', 'datetime_updated'})

    def test_settings_have_no_multivalued_column(self):
        columns = {c['name'] for c in inspect(db.engine).get_columns('local_reminder_settings')}

        self.assertNotIn('buttons', columns)
        self.assertNotIn('show_update_button', columns)  # qué botones lleva es de la plantilla, no un ajuste
        self.assertIn('consent_text', columns)

    def test_skip_reasons_of_the_pure_logic_are_valid_reminder_statuses(self):
        pure = {rc.SKIP_TOO_LATE, rc.SKIP_CANCELLED, rc.SKIP_MOVED, rc.SKIP_NO_CONTACT, rc.SKIP_OPTED_OUT,
                rc.SKIP_BLOCKED}

        self.assertTrue(pure <= set(REMINDER_TERMINAL_SKIPPED))
        self.assertTrue(set(REMINDER_TERMINAL_SKIPPED) <= set(REMINDER_STATUSES))


class TestDefaults(ReminderSchemaTestCase):

    def test_booking_created_without_the_client_has_none(self):
        self.assertIsNone(self.booking().client_id)

    def test_booking_inserted_by_old_code_still_works(self):
        db.session.execute(text(
            "INSERT INTO booking (datetime_init, datetime_end, status_id, datetime_created, datetime_updated, "
            "email_confirm, email_confirmed, email_cancelled, email_updated) "
            "VALUES ('2030-06-11 12:00:00', '2030-06-11 13:00:00', 2, '2030-06-01 10:00:00', '2030-06-01 10:00:00', "
            "0, 0, 0, 0)"))
        db.session.commit()

        self.assertEqual(db.session.execute(text('SELECT COUNT(*) FROM booking')).scalar(), 1)

    def test_a_booking_without_consent_row_has_not_accepted(self):
        booking = self.booking()

        self.assertEqual(ReminderConsentModel.query.filter_by(booking_id=booking.id).count(), 0)

    def test_local_reminder_settings_defaults_are_safe(self):
        self.add_commit(LocalReminderSettingsModel(local_id=self.local_id, **stamps()))

        s = LocalReminderSettingsModel.query.one()

        self.assertIs(s.enabled, False)
        self.assertEqual((s.channel, s.rollout_mode, s.rollout_percent), ('email', 'allowlist', 0))
        self.assertEqual((s.hours_before, s.min_minutes), (24, 60))
        self.assertEqual(s.consent_text, DEFAULT_CONSENT_TEXT)
        self.assertIsNone(s.unsubscribe_link)  # sin enlace de baja hasta que el dueño lo configure

    def test_settings_inserted_with_plain_sql_get_database_defaults(self):
        db.session.execute(text(
            "INSERT INTO local_reminder_settings (local_id, datetime_created, datetime_updated) "
            "VALUES (:l, '2030-06-01 10:00:00', '2030-06-01 10:00:00')"), {'l': self.local_id})
        db.session.commit()

        row = db.session.execute(text(
            'SELECT enabled, channel, hours_before, consent_text FROM local_reminder_settings')).one()

        self.assertEqual(tuple(row), (0, 'email', 24, DEFAULT_CONSENT_TEXT))

    def test_reminder_row_defaults(self):
        booking = self.booking()
        self.add_commit(self.reminder(booking))

        reminder = ReminderModel.query.one()

        self.assertEqual((reminder.status, reminder.attempts), (REMINDER_PENDING, 0))


class TestUniqueConstraints(ReminderSchemaTestCase):

    def test_one_reminder_per_booking_and_appointment_start(self):
        booking = self.booking()
        self.add_commit(self.reminder(booking))

        self.assert_rejected(self.reminder(booking, channel='whatsapp'))  # otro canal, misma reserva y hora

    def test_same_booking_with_another_appointment_start_gets_its_own_reminder(self):
        booking = self.booking()
        for start in (datetime.datetime(2030, 6, 11, 12, 0), datetime.datetime(2030, 6, 11, 16, 0)):
            self.add_commit(self.reminder(booking, appointment_start=start))

        self.assertEqual(ReminderModel.query.count(), 2)

    def test_client_is_unique_per_local_and_phone(self):
        make = lambda local: ClientModel(local_id=local, phone_norm='34600000000', datetime_created=NOW)
        self.add_commit(make(self.local_id), make('b' * 32))  # otro local: vale

        self.assert_rejected(make(self.local_id))

    def test_one_enrollment_per_client_and_channel(self):
        client = ClientModel(local_id=self.local_id, phone_norm='34600000000', datetime_created=NOW)
        self.add_commit(client)
        enroll = lambda channel: ReminderEnrollmentModel(client_id=client.id, channel=channel, source='allowlist',
                                                         datetime_created=NOW)
        self.add_commit(enroll('email'), enroll('whatsapp'))

        self.assert_rejected(enroll('email'))

    def test_one_consent_decision_per_booking(self):
        booking = self.booking()
        make = lambda accepted: ReminderConsentModel(booking_id=booking.id, accepted=accepted, consent_text='Texto',
                                                     datetime_created=NOW)
        self.add_commit(make(True))

        self.assert_rejected(make(False))

    def test_blocked_email_is_unique_per_local(self):
        make = lambda local: BlockedEmailModel(local_id=local, email_norm='a@example.com', source='staff',
                                               datetime_created=NOW)
        self.add_commit(make(self.local_id), make('b' * 32))

        self.assert_rejected(make(self.local_id))

    def test_blocked_phone_is_unique_per_local(self):
        make = lambda local: BlockedPhoneModel(local_id=local, phone_norm='34600000000', source='staff',
                                               datetime_created=NOW)
        self.add_commit(make(self.local_id), make('b' * 32))

        self.assert_rejected(make(self.local_id))

    def test_blocking_an_email_does_not_block_a_phone(self):
        self.add_commit(BlockedEmailModel(local_id=self.local_id, email_norm='a@example.com', source='staff',
                                          datetime_created=NOW))

        self.assertEqual(BlockedPhoneModel.query.count(), 0)

    def test_one_settings_quiet_hours_and_activation_row_per_local(self):
        self.add_commit(LocalReminderSettingsModel(local_id=self.local_id, **stamps()),
                        LocalReminderQuietHoursModel(local_id=self.local_id, quiet_start=datetime.time(21, 0),
                                                     quiet_end=datetime.time(8, 0), **stamps()),
                        LocalReminderActivationModel(local_id=self.local_id, datetime_created=NOW))

        self.assert_rejected(LocalReminderSettingsModel(local_id=self.local_id, **stamps()))
        self.assert_rejected(LocalReminderQuietHoursModel(local_id=self.local_id, quiet_start=datetime.time(1, 0),
                                                          quiet_end=datetime.time(2, 0), **stamps()))
        self.assert_rejected(LocalReminderActivationModel(local_id=self.local_id, datetime_created=NOW))


class TestCatalogs(ReminderSchemaTestCase):
    """Canal y estado son catálogos con FK (como `status` de la reserva): la BD rechaza valores que no existan."""

    def test_catalogs_hold_exactly_the_values_of_the_code(self):
        self.assertEqual({c.code for c in ReminderChannelModel.query}, set(REMINDER_CHANNELS))
        self.assertEqual({s.code for s in ReminderStatusModel.query}, set(REMINDER_STATUSES))

    def test_the_pure_logic_uses_the_same_channels_as_the_catalog(self):
        self.assertEqual(set(rc.CHANNELS), set(REMINDER_CHANNELS))

    def test_reminder_status_must_exist_in_the_catalog(self):
        booking = self.booking()

        self.assert_rejected(self.reminder(booking, status='failed'))  # `failed` ya no existe: es `pending` + intentos
        self.add_commit(self.reminder(booking, status=REMINDER_SENT))

    def test_reminder_channel_must_exist_in_the_catalog(self):
        self.assert_rejected(self.reminder(self.booking(), channel='sms'))

    def test_enrollment_and_settings_channel_must_exist_in_the_catalog(self):
        client = ClientModel(local_id=self.local_id, phone_norm='34600000000', datetime_created=NOW)
        self.add_commit(client)

        self.assert_rejected(ReminderEnrollmentModel(client_id=client.id, channel='sms', source='allowlist',
                                                     datetime_created=NOW))
        self.assert_rejected(LocalReminderSettingsModel(local_id=self.local_id, **stamps(channel='sms')))

    def test_a_new_channel_is_just_a_row(self):
        self.add_commit(ReminderChannelModel(code='sms', description='SMS'))

        self.add_commit(self.reminder(self.booking(), channel='sms'))

        self.assertEqual(ReminderModel.query.one().channel, 'sms')

    def test_a_catalog_value_in_use_cannot_be_deleted(self):
        self.add_commit(self.reminder(self.booking()))

        with self.assertRaises(IntegrityError):
            db.session.execute(text("DELETE FROM reminder_status WHERE code = 'pending'"))
            db.session.commit()
        db.session.rollback()


class TestConsentText(ReminderSchemaTestCase):

    def test_the_consent_keeps_the_text_the_client_saw_even_if_the_setting_changes_later(self):
        settings = LocalReminderSettingsModel(local_id=self.local_id, consent_text='Texto antiguo', **stamps())
        booking = self.booking()
        self.add_commit(settings)
        self.add_commit(ReminderConsentModel(booking_id=booking.id, accepted=True,
                                             consent_text=settings.consent_text, datetime_created=NOW))

        settings.consent_text = 'Texto nuevo'
        db.session.commit()

        self.assertEqual(ReminderConsentModel.query.one().consent_text, 'Texto antiguo')

    def test_the_consent_text_is_mandatory(self):
        booking = self.booking()

        self.assert_rejected(ReminderConsentModel(booking_id=booking.id, accepted=True, datetime_created=NOW))

    def test_the_default_text_is_the_one_of_the_pure_logic(self):
        self.assertEqual(DEFAULT_CONSENT_TEXT, rc.DEFAULT_CONSENT_TEXT)


class TestCheckConstraints(ReminderSchemaTestCase):

    def test_reminder_attempts_cannot_be_negative(self):
        self.assert_rejected(self.reminder(self.booking(), attempts=-1))

    def test_enrollment_source(self):
        client = ClientModel(local_id=self.local_id, phone_norm='34600000000', datetime_created=NOW)
        self.add_commit(client)

        self.assert_rejected(ReminderEnrollmentModel(client_id=client.id, channel='email', source='random',
                                                     datetime_created=NOW))

    def test_blocked_sources(self):
        self.assert_rejected(BlockedEmailModel(local_id=self.local_id, email_norm='a@example.com', source='stop',
                                               datetime_created=NOW))
        self.assert_rejected(BlockedPhoneModel(local_id=self.local_id, phone_norm='34600000000',
                                               source='unsubscribe', datetime_created=NOW))

    def test_settings_values_are_validated_by_the_database(self):
        for bad in ({'rollout_mode': 'random'}, {'rollout_percent': 101},
                    {'rollout_percent': -1}, {'hours_before': 0}, {'min_minutes': -1}):
            self.assert_rejected(LocalReminderSettingsModel(local_id=self.local_id, **stamps(**bad)))

    def test_quiet_hours_cannot_have_zero_length(self):
        self.assert_rejected(LocalReminderQuietHoursModel(local_id=self.local_id, quiet_start=datetime.time(8, 0),
                                                          quiet_end=datetime.time(8, 0), **stamps()))

    def test_quiet_hours_can_cross_midnight(self):
        self.add_commit(LocalReminderQuietHoursModel(local_id=self.local_id, quiet_start=datetime.time(21, 0),
                                                     quiet_end=datetime.time(8, 0), **stamps()))

        self.assertEqual(LocalReminderQuietHoursModel.query.count(), 1)


def sql_files():
    return sorted(MIGRATIONS.glob('reminders-M*.sql'))


def strip_comments(sql):
    return re.sub(r'--[^\n]*', '', sql)


def created_tables(sql):
    """{tabla: (columnas, UNIQUE, índices KEY, CHECK)} de los CREATE TABLE del SQL."""
    found = {}
    for name, body in re.findall(r'CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);', sql, re.S):
        columns = {m.group(1) for m in re.finditer(r'^\s+(\w+) [A-Z]', body, re.M)
                   if m.group(1) not in ('PRIMARY', 'CONSTRAINT', 'KEY', 'FOREIGN')}
        found[name] = (columns,
                       set(re.findall(r'CONSTRAINT (\w+) UNIQUE', body)),
                       set(re.findall(r'^\s+KEY (\w+)', body, re.M)),
                       set(re.findall(r'CONSTRAINT (\w+) CHECK', body)))
    for table, column in re.findall(r'ALTER TABLE (\w+)\s+ADD COLUMN IF NOT EXISTS (\w+)', sql):  # columnas añadidas después (M5)
        if table in found:
            found[table][0].add(column)
    return found


class TestVersionedDdlMatchesModels(ReminderSchemaTestCase):

    def setUp(self):
        super().setUp()
        self.sql = strip_comments('\n'.join(f.read_text(encoding='utf-8') for f in sql_files()))

    def test_the_six_revisions_exist(self):
        names = [f.name for f in sql_files()]

        self.assertEqual(len(names), 6)
        self.assertTrue(all(any(n.startswith('reminders-M%d-' % i) for n in names) for i in range(1, 7)))

    def test_every_new_table_is_created_with_the_same_columns_as_its_model(self):
        created = created_tables(self.sql)

        self.assertEqual(set(created), set(NEW_TABLES))
        for table in NEW_TABLES:
            self.assertEqual(created[table][0], {c['name'] for c in inspect(db.engine).get_columns(table)}, table)

    def test_unique_index_and_check_names_match_the_models(self):
        created = created_tables(self.sql)
        inspector = inspect(db.engine)

        for table in NEW_TABLES:
            self.assertEqual(created[table][1], {u['name'] for u in inspector.get_unique_constraints(table)}, table)
            self.assertEqual(created[table][2],
                             {i['name'] for i in inspector.get_indexes(table) if not i['unique']}, table)
            self.assertEqual(created[table][3], {c['name'] for c in inspector.get_check_constraints(table)}, table)

    def test_catalog_seeds_in_the_ddl_match_the_code(self):
        seeds = {}
        for table, body in re.findall(r'INSERT IGNORE INTO (\w+) \(code, description\) VALUES(.*?);', self.sql, re.S):
            seeds[table] = set(re.findall(r"\('(\w+)',", body))

        self.assertEqual(seeds, {'reminder_channel': set(REMINDER_CHANNELS),
                                 'reminder_status': set(REMINDER_STATUSES)})

    def test_channel_and_status_columns_reference_their_catalogs(self):
        for table, column, catalog in (('reminder', 'channel', 'reminder_channel'),
                                       ('reminder', 'status', 'reminder_status'),
                                       ('reminder_enrollment', 'channel', 'reminder_channel'),
                                       ('local_reminder_settings', 'channel', 'reminder_channel')):
            body = re.search(r'CREATE TABLE IF NOT EXISTS %s \((.*?)\n\);' % table, self.sql, re.S).group(1)
            self.assertIn('FOREIGN KEY (%s) REFERENCES %s (code)' % (column, catalog), body, '%s.%s' % (table, column))
            self.assertEqual(
                {fk['referred_table'] for fk in inspect(db.engine).get_foreign_keys(table)
                 if fk['constrained_columns'] == [column]}, {catalog})

    def test_booking_alter_adds_exactly_the_client_column_and_the_indexes(self):
        added = set()
        for block in re.findall(r'ALTER TABLE booking\b(.*?);', self.sql, re.S):
            added.update(re.findall(r'ADD COLUMN IF NOT EXISTS (\w+)', block))

        self.assertEqual(added, {'client_id'})
        self.assertIn('ix_booking_status_datetime_init (status_id, datetime_init)', self.sql)
        self.assertIn('FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE SET NULL', self.sql)

    def test_local_settings_is_not_altered(self):
        self.assertNotIn('ALTER TABLE local_settings', self.sql)

    def test_new_tables_declare_every_column_not_null(self):
        for table, (columns, *_rest) in created_tables(self.sql).items():
            body = re.search(r'CREATE TABLE IF NOT EXISTS %s \((.*?)\n\);' % table, self.sql, re.S).group(1)
            for column in columns - {'id'}:
                match = re.search(r'^\s+%s [^\n]*' % column, body, re.M)
                if match is None:  # columna añadida por un ALTER: la comprueba el test siguiente
                    continue
                self.assertIn('NOT NULL', match.group(0), '%s.%s' % (table, column))

    def test_the_column_added_by_alter_is_the_optional_unsubscribe_link(self):
        added = re.findall(r'ALTER TABLE (?!booking\b)(\w+)\s+ADD COLUMN IF NOT EXISTS (\w+) ([^;]*);', self.sql)

        self.assertEqual({(t, c) for t, c, _ in added}, {('local_reminder_settings', 'unsubscribe_link')})
        for table, column, definition in added:
            self.assertIn('NULL DEFAULT NULL', definition, '%s.%s' % (table, column))
            self.assertNotIn('NOT NULL', definition, '%s.%s' % (table, column))

    def test_ddl_is_additive_only(self):
        forbidden = re.compile(r'\b(DROP|TRUNCATE|UPDATE)\b|(?<!ON )\bDELETE\b', re.I)  # ON DELETE CASCADE vale

        self.assertIsNone(forbidden.search(self.sql))

    def test_local_id_columns_match_the_production_char_32_type(self):
        for match in re.finditer(r'local_id (\w+\(\d+\))', self.sql):
            self.assertEqual(match.group(1), 'CHAR(32)')
