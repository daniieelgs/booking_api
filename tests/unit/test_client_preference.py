"""Preferencia del cliente (#240): la tabla `client_preference`, su escritura al reservar, su lectura (con respaldo en la regla
antigua durante la transición), que sobrevive al borrado de las reservas y el relleno desde `reminder_consent`."""
import datetime
import re
from pathlib import Path
from unittest import mock

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from db import db
from helpers import ClientPreferenceController as cpc
from helpers import ReminderConsentController as rcc
from helpers.ClientPreferenceBackfill import backfill_client_preferences
from helpers.ReminderSender import client_preference as sender_preference
from helpers.ReminderSweep import _client_preferences as sweep_preferences
from models.booking import BookingModel
from models.client import ClientModel
from models.client_preference import PREFERENCE_PURPOSES, PURPOSE_REMINDERS, ClientPreferenceModel, PreferencePurposeModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.reminder_consent import ReminderConsentModel
from tests.unit.db_support import DbTestCase
from tests.unit.test_reminder_schema import created_tables, strip_comments

A, B = 'a' * 32, 'b' * 32
T0 = datetime.datetime(2030, 6, 1, 10, 0)
T1 = T0 + datetime.timedelta(days=1)
T2 = T0 + datetime.timedelta(days=2)
SQL = Path(__file__).resolve().parents[2] / 'docs' / 'migrations' / 'preferences-M1-client-preference.sql'


class PreferenceTestCase(DbTestCase):

    def seed(self):
        super().seed()
        for local_id, email in ((A, 'a@example.com'), (B, 'b@example.com')):
            db.session.add(LocalModel(id=local_id, name='L', tlf='600000000', email=email, location='Europe/Madrid', password='x'))
        db.session.add(LocalReminderSettingsModel(local_id=A, datetime_created=T0, datetime_updated=T0, consent_text='Texto A'))
        db.session.commit()
        db.session.execute(text('PRAGMA foreign_keys = ON'))  # SQLite no aplica las claves ajenas por defecto; MariaDB sí

    def client(self, phone='34600000001', local_id=A):
        client = ClientModel(local_id=local_id, phone_norm=phone, datetime_created=T0)
        db.session.add(client)
        db.session.commit()
        return client

    def booking(self, client, created=T0, tlf='600000001'):
        booking = BookingModel(datetime_init=datetime.datetime(2030, 7, 1, 12, 0), datetime_end=datetime.datetime(2030, 7, 1, 13, 0),
                               status_id=2, client_tlf=tlf, client_email='ana@example.com', client_id=client.id if client else None,
                               datetime_created=created, datetime_updated=created)
        db.session.add(booking)
        db.session.commit()
        return booking

    def consent(self, booking, accepted, text_='Texto', created=T0):
        row = ReminderConsentModel(booking_id=booking.id, accepted=accepted, consent_text=text_, datetime_created=created)
        db.session.add(row)
        db.session.commit()
        return row

    def preference(self, client):
        return ClientPreferenceModel.query.filter_by(client_id=client.id, purpose=PURPOSE_REMINDERS).first()


class TestTheTable(PreferenceTestCase):

    def test_the_catalog_holds_exactly_the_purposes_of_the_code(self):
        self.assertEqual({p.code for p in PreferencePurposeModel.query}, set(PREFERENCE_PURPOSES))
        self.assertEqual(set(PREFERENCE_PURPOSES), {'reminders'})

    def test_it_has_no_nullable_column(self):
        for table in ('preference_purpose', 'client_preference'):
            nullable = [c['name'] for c in inspect(db.engine).get_columns(table) if c['nullable'] and not c['primary_key']]
            self.assertEqual(nullable, [], table)

    def test_it_keeps_the_text_and_the_moment_of_the_decision(self):
        client = self.client()
        cpc.set_preference(client.id, True, 'Quiero recordatorios', T1)

        row = self.preference(client)
        self.assertEqual((row.accepted, row.consent_text, row.datetime_created), (True, 'Quiero recordatorios', T1))

    def test_one_row_per_client_and_purpose(self):
        client = self.client()
        db.session.add(ClientPreferenceModel(client_id=client.id, purpose='reminders', accepted=True, consent_text='x', datetime_created=T0))
        db.session.commit()

        db.session.add(ClientPreferenceModel(client_id=client.id, purpose='reminders', accepted=False, consent_text='y', datetime_created=T1))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_the_purpose_must_exist_in_the_catalog(self):
        client = self.client()
        db.session.add(ClientPreferenceModel(client_id=client.id, purpose='promotions', accepted=True, consent_text='x', datetime_created=T0))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_a_new_purpose_is_just_a_row_and_does_not_collide_with_reminders(self):
        client = self.client()
        db.session.add(PreferencePurposeModel(code='promotions', description='Promociones'))
        db.session.commit()
        cpc.set_preference(client.id, True, 'Recordatorios', T0)
        cpc.set_preference(client.id, False, 'Promociones', T0, purpose='promotions')

        rows = {r.purpose: r.accepted for r in ClientPreferenceModel.query.filter_by(client_id=client.id)}
        self.assertEqual(rows, {'reminders': True, 'promotions': False})

    def test_deleting_the_client_deletes_the_preference(self):
        client = self.client()
        cpc.set_preference(client.id, True, 'x', T0)

        db.session.delete(client)
        db.session.commit()

        self.assertEqual(ClientPreferenceModel.query.count(), 0)


class TestSetPreference(PreferenceTestCase):

    def test_the_latest_decision_replaces_the_previous_one(self):
        client = self.client()
        cpc.set_preference(client.id, True, 'uno', T0)
        self.assertTrue(cpc.set_preference(client.id, False, 'dos', T1))

        row = self.preference(client)
        self.assertEqual((row.accepted, row.consent_text, row.datetime_created), (False, 'dos', T1))
        self.assertEqual(ClientPreferenceModel.query.count(), 1)

    def test_an_older_decision_does_not_replace_a_newer_one(self):
        client = self.client()
        cpc.set_preference(client.id, False, 'nueva', T1)

        self.assertFalse(cpc.set_preference(client.id, True, 'vieja', T0))
        self.assertEqual((self.preference(client).accepted, self.preference(client).datetime_created), (False, T1))

    def test_a_client_who_unticks_and_later_ticks_ends_up_accepting(self):
        client = self.client()
        cpc.set_preference(client.id, False, 'no', T0)
        cpc.set_preference(client.id, True, 'si', T1)

        self.assertTrue(self.preference(client).accepted)

    def test_a_row_created_by_another_process_in_between_is_not_a_failure(self):
        client = self.client()
        real_query = db.session.query
        calls = {'n': 0}

        def racing_query(*args, **kwargs):
            query = real_query(*args, **kwargs)
            if args and args[0] is ClientPreferenceModel and calls['n'] == 0:
                calls['n'] += 1
                other = db.session.get_bind()  # otro proceso inserta justo después de que esta lectura no vea la fila
                with other.begin() as conn:
                    conn.execute(text("INSERT INTO client_preference (client_id, purpose, accepted, consent_text, datetime_created) "
                                      "VALUES (:c, 'reminders', 0, 'otro', :t)"), {'c': client.id, 't': T0})
                return real_query(ClientPreferenceModel).filter(ClientPreferenceModel.id < 0)  # esta lectura no ve la fila
            return query

        with mock.patch.object(db.session, 'query', side_effect=racing_query):
            self.assertTrue(cpc.set_preference(client.id, True, 'mio', T1))

        self.assertEqual(ClientPreferenceModel.query.count(), 1)
        self.assertEqual((self.preference(client).accepted, self.preference(client).consent_text), (True, 'mio'))


class TestWrittenWhenBooking(PreferenceTestCase):

    def register(self, opt_in, tlf='600000001', local_id=A):
        booking = self.booking(None, tlf=tlf)
        rcc.register_booking_reminder_data(booking, local_id, opt_in)
        return booking

    def test_a_ticked_box_stores_the_clients_preference_with_the_text_and_the_moment(self):
        booking = self.register(True)

        row = ClientPreferenceModel.query.one()
        consent = ReminderConsentModel.query.filter_by(booking_id=booking.id).one()
        self.assertEqual((row.client_id, row.accepted, row.consent_text), (booking.client_id, True, 'Texto A'))
        self.assertEqual(row.datetime_created, consent.datetime_created)

    def test_an_unticked_box_stores_a_refusal(self):
        self.register(False)

        self.assertFalse(ClientPreferenceModel.query.one().accepted)

    def test_a_later_booking_with_another_decision_replaces_it(self):
        self.register(False)
        self.register(True)

        row = ClientPreferenceModel.query.one()
        self.assertTrue(row.accepted)

    def test_without_the_field_nothing_is_stored(self):
        self.register(None)

        self.assertEqual(ClientPreferenceModel.query.count(), 0)
        self.assertEqual(ReminderConsentModel.query.count(), 0)

    def test_a_booking_without_a_usable_phone_has_no_client_so_no_preference(self):
        booking = self.register(True, tlf='')

        self.assertIsNone(booking.client_id)
        self.assertEqual(ClientPreferenceModel.query.count(), 0)
        self.assertEqual(ReminderConsentModel.query.filter_by(booking_id=booking.id).count(), 1)  # la casilla de la reserva sí

    def test_a_failure_saving_the_preference_does_not_lose_the_booking_consent(self):
        with mock.patch('helpers.ReminderConsentController.set_preference', side_effect=RuntimeError('boom')):
            booking = self.register(True)

        self.assertEqual(ReminderConsentModel.query.filter_by(booking_id=booking.id).count(), 1)
        self.assertEqual(ClientPreferenceModel.query.count(), 0)

    def test_the_same_phone_in_another_local_is_another_client(self):
        self.register(True)
        self.register(False, local_id=B)

        self.assertEqual({(r.client.local_id if hasattr(r, 'client') else None) for r in []}, set())
        rows = {ClientModel.query.get(r.client_id).local_id: r.accepted for r in ClientPreferenceModel.query}
        self.assertEqual(rows, {A: True, B: False})


class TestReading(PreferenceTestCase):

    def test_the_table_is_what_is_read(self):
        client = self.client()
        cpc.set_preference(client.id, False, 'vigente', T1)

        self.assertEqual(cpc.reminder_preferences(db.session, [client.id]), {client.id: (False, 'vigente')})

    def test_the_table_wins_over_the_old_rule(self):
        client = self.client()
        self.consent(self.booking(client), True, 'de la reserva')
        cpc.set_preference(client.id, False, 'de la tabla', T1)

        self.assertEqual(cpc.reminder_preferences(db.session, [client.id])[client.id], (False, 'de la tabla'))

    def test_without_a_row_it_falls_back_to_the_latest_booking_decision(self):
        client = self.client()
        self.consent(self.booking(client, created=T0), True, 'vieja')
        self.consent(self.booking(client, created=T1), False, 'reciente')

        self.assertEqual(cpc.reminder_preferences(db.session, [client.id]), {client.id: (False, 'reciente')})

    def test_a_client_who_never_decided_is_absent(self):
        client = self.client()

        self.assertEqual(cpc.reminder_preferences(db.session, [client.id]), {})
        self.assertEqual(sender_preference(client), (None, None))
        self.assertEqual(sender_preference(None), (None, None))

    def test_no_clients_no_query(self):
        self.assertEqual(cpc.reminder_preferences(db.session, []), {})

    def test_the_sender_and_the_sweep_read_the_same_thing(self):
        with_row, without_row = self.client('34600000001'), self.client('34600000002')
        cpc.set_preference(with_row.id, False, 'tabla', T1)
        self.consent(self.booking(without_row), True, 'reserva')

        ids = [with_row.id, without_row.id]
        self.assertEqual(sweep_preferences(db.session, ids), {with_row.id: (False, 'tabla'), without_row.id: (True, 'reserva')})
        self.assertEqual(sender_preference(with_row), (False, 'tabla'))
        self.assertEqual(sender_preference(without_row), (True, 'reserva'))

    def test_the_sweep_reads_all_clients_in_a_fixed_number_of_queries(self):
        clients = [self.client('3460000%04d' % i) for i in range(8)]
        for c in clients[:4]:
            cpc.set_preference(c.id, True, 't', T0)
        for c in clients[4:]:
            self.consent(self.booking(c), False)
        ids = [c.id for c in clients]  # se leen antes de contar: los objetos caducan tras cada commit
        statements = []
        from sqlalchemy import event
        counter = lambda conn, cursor, statement, *a: statements.append(statement)  # noqa: E731
        event.listen(db.engine, 'before_cursor_execute', counter)
        try:
            cpc.reminder_preferences(db.session, ids)
        finally:
            event.remove(db.engine, 'before_cursor_execute', counter)

        self.assertLessEqual(len(statements), 2)


class TestItSurvivesDeletingTheBookings(PreferenceTestCase):
    """Lo que motiva #240: al borrar las reservas a los 12 meses (#220) la preferencia del cliente no se pierde."""

    def test_the_preference_outlives_the_booking_and_its_consent(self):
        booking = self.booking(None)
        rcc.register_booking_reminder_data(booking, A, False)
        client_id = booking.client_id
        self.assertIsNotNone(client_id)

        db.session.delete(booking)
        db.session.commit()

        self.assertEqual(ReminderConsentModel.query.count(), 0)  # la casilla de la reserva se fue con ella
        self.assertEqual(cpc.reminder_preferences(db.session, [client_id]), {client_id: (False, 'Texto A')})

    def test_without_the_table_the_refusal_would_have_been_lost(self):
        """Contraste: con solo la regla antigua, borrar la reserva dejaría al cliente como 'nunca decidió'."""
        client = self.client()
        booking = self.booking(client)
        self.consent(booking, False)

        db.session.delete(booking)
        db.session.commit()

        self.assertEqual(cpc.legacy_reminder_preferences(db.session, [client.id]), {})


class TestBackfill(PreferenceTestCase):

    def run_backfill(self, **kwargs):
        return backfill_client_preferences(pause_seconds=0, **kwargs)

    def test_it_copies_the_latest_decision_with_its_text_and_moment(self):
        client = self.client()
        self.consent(self.booking(client, created=T0), True, 'vieja', created=T0)
        self.consent(self.booking(client, created=T1), False, 'reciente', created=T1)

        summary = self.run_backfill()

        row = self.preference(client)
        self.assertEqual((row.accepted, row.consent_text, row.datetime_created), (False, 'reciente', T1))
        self.assertEqual((summary.scanned, summary.created, summary.updated, summary.unchanged, summary.no_decision), (1, 1, 0, 0, 0))

    def test_the_result_is_the_same_decision_the_old_rule_gives(self):
        clients = [self.client('3460000%04d' % i) for i in range(6)]
        for i, client in enumerate(clients):
            self.consent(self.booking(client, created=T0), i % 2 == 0, 'a%d' % i, created=T0)
            self.consent(self.booking(client, created=T1), i % 3 == 0, 'b%d' % i, created=T1)
        ids = [c.id for c in clients]
        before = cpc.legacy_reminder_preferences(db.session, ids)

        self.run_backfill()

        self.assertEqual(cpc.reminder_preferences(db.session, ids), before)
        self.assertEqual({r.client_id: (r.accepted, r.consent_text) for r in ClientPreferenceModel.query}, before)

    def test_it_is_idempotent(self):
        client = self.client()
        self.consent(self.booking(client), True)
        self.run_backfill()

        again = self.run_backfill()

        self.assertEqual((again.created, again.updated, again.unchanged), (0, 0, 1))
        self.assertEqual(ClientPreferenceModel.query.count(), 1)

    def test_a_newer_decision_written_by_the_old_code_is_picked_up_on_a_rerun(self):
        client = self.client()
        self.consent(self.booking(client, created=T0), True, created=T0)
        self.run_backfill()
        self.consent(self.booking(client, created=T2), False, 'tras desplegar', created=T2)

        again = self.run_backfill()

        self.assertEqual((again.updated, again.unchanged), (1, 0))
        self.assertEqual((self.preference(client).accepted, self.preference(client).datetime_created), (False, T2))

    def test_it_never_overwrites_a_newer_decision_already_in_the_table(self):
        client = self.client()
        self.consent(self.booking(client, created=T0), True, created=T0)
        cpc.set_preference(client.id, False, 'del código nuevo', T2)

        again = self.run_backfill()

        self.assertEqual((again.updated, again.unchanged), (0, 1))
        self.assertEqual(self.preference(client).consent_text, 'del código nuevo')

    def test_dry_run_writes_nothing_and_reports_what_it_would_do(self):
        self.consent(self.booking(self.client()), True)

        summary = self.run_backfill(dry_run=True)

        self.assertEqual(ClientPreferenceModel.query.count(), 0)
        self.assertEqual((summary.created, summary.dry_run), (1, True))

    def test_clients_who_never_decided_get_no_row(self):
        self.client('34600000001')
        decided = self.client('34600000002')
        self.consent(self.booking(decided), True)

        summary = self.run_backfill()

        self.assertEqual((summary.scanned, summary.created, summary.no_decision), (2, 1, 1))
        self.assertEqual(ClientPreferenceModel.query.count(), 1)

    def test_it_can_be_limited_to_one_local(self):
        in_a, in_b = self.client('34600000001', A), self.client('34600000001', B)
        self.consent(self.booking(in_a), True)
        self.consent(self.booking(in_b), True)

        self.run_backfill(local_id=B)

        self.assertEqual([r.client_id for r in ClientPreferenceModel.query], [in_b.id])

    def test_it_works_in_several_batches(self):
        clients = [self.client('3460000%04d' % i) for i in range(7)]
        for client in clients:
            self.consent(self.booking(client), True)
        sleeps = []

        summary = backfill_client_preferences(batch_size=3, pause_seconds=0.5, sleep=sleeps.append)

        self.assertEqual((summary.batches, summary.created, ClientPreferenceModel.query.count()), (3, 7, 7))
        self.assertEqual(sleeps, [0.5, 0.5])  # entre lotes, no tras el último

    def test_a_batch_size_below_one_is_rejected(self):
        with self.assertRaises(ValueError):
            backfill_client_preferences(batch_size=0)

    def test_it_does_not_touch_the_bookings(self):
        client = self.client()
        booking = self.booking(client)
        self.consent(booking, True)
        before = (booking.client_id, booking.datetime_updated)

        self.run_backfill()
        db.session.refresh(booking)

        self.assertEqual((booking.client_id, booking.datetime_updated), before)


class TestVersionedDdl(PreferenceTestCase):

    def setUp(self):
        super().setUp()
        self.sql = strip_comments(SQL.read_text(encoding='utf-8'))

    def test_it_creates_the_same_columns_as_the_models(self):
        created = created_tables(self.sql)

        self.assertEqual(set(created), {'preference_purpose', 'client_preference'})
        for table, (columns, uniques, _keys, _checks) in created.items():
            self.assertEqual(columns, {c['name'] for c in inspect(db.engine).get_columns(table)}, table)
            self.assertEqual(uniques, {u['name'] for u in inspect(db.engine).get_unique_constraints(table)}, table)

    def test_every_column_is_not_null(self):
        for table, (columns, *_rest) in created_tables(self.sql).items():
            body = re.search(r'CREATE TABLE IF NOT EXISTS %s \((.*?)\n\);' % table, self.sql, re.S).group(1)
            for column in columns - {'id'}:
                self.assertIn('NOT NULL', re.search(r'^\s+%s [^\n]*' % column, body, re.M).group(0), '%s.%s' % (table, column))

    def test_the_catalog_seed_matches_the_code(self):
        seeds = re.findall(r"INSERT IGNORE INTO preference_purpose \(code, description\) VALUES(.*?);", self.sql, re.S)

        self.assertEqual(set(re.findall(r"\('(\w+)',", seeds[0])), set(PREFERENCE_PURPOSES))

    def test_the_client_foreign_key_cascades_and_the_purpose_references_the_catalog(self):
        self.assertIn('FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE CASCADE', self.sql)
        self.assertIn('FOREIGN KEY (purpose) REFERENCES preference_purpose (code)', self.sql)

    def test_it_only_adds_tables(self):
        self.assertNotRegex(self.sql, r'(?im)^\s*(ALTER|DROP|UPDATE|DELETE)\b')
        self.assertEqual(set(re.findall(r'CREATE TABLE IF NOT EXISTS (\w+)', self.sql)), {'preference_purpose', 'client_preference'})

    def test_init_sql_declares_the_same_tables(self):
        init = (Path(__file__).resolve().parents[2] / 'db' / 'init.sql').read_text(encoding='utf-8')

        self.assertIn('CREATE TABLE client_preference', init)
        self.assertIn('CREATE TABLE preference_purpose', init)
        self.assertIn('DROP TABLE IF EXISTS client_preference', init)
        self.assertIn("('reminders', 'Recordatorios de cita')", init)
