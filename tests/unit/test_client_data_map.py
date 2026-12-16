"""Mapa de datos del cliente (#218): toda tabla con datos de cliente está registrada y el mapa es coherente con los modelos reales."""
import os
import unittest
from unittest import mock

import sqlalchemy as sa

from app import db  # importar la app carga todos los modelos en el metadata
from helpers import ClientDataMap as cdm

DOC = os.path.join(os.path.dirname(__file__), '..', '..', 'docs', 'client-data-map.md')


def synthetic_metadata(*tables):
    metadata = sa.MetaData()
    sa.Table('client', metadata, sa.Column('id', sa.Integer, primary_key=True))
    sa.Table('booking', metadata, sa.Column('id', sa.Integer, primary_key=True))
    for name, columns in tables:
        sa.Table(name, metadata, sa.Column('id', sa.Integer, primary_key=True), *columns)
    return metadata


class TestRealModels(unittest.TestCase):

    def test_the_map_matches_the_models(self):
        self.assertEqual(cdm.problems(db.metadata), [])

    def test_every_mapped_table_is_a_real_table(self):
        self.assertTrue(set(cdm.mapped_tables()) <= set(db.metadata.tables))

    def test_a_table_cannot_be_both_client_data_and_exempt(self):
        self.assertFalse(set(cdm.CLIENT_DATA_MAP) & set(cdm.NOT_CLIENT_DATA))

    def test_the_booking_personal_columns_are_the_four_the_plan_names(self):
        self.assertEqual(set(cdm.get('booking').columns), {'client_name', 'client_tlf', 'client_email', 'comment'})

    def test_every_table_the_issue_names_is_mapped(self):
        expected = {'booking', 'client', 'reminder_consent', 'reminder_enrollment', 'reminder', 'blocked_email', 'blocked_phone',
                    'local_reminder_excluded_phone'}
        self.assertTrue(expected <= set(cdm.mapped_tables()))

    def test_erasing_a_client_never_leaves_personal_columns_untouched(self):
        for entry in cdm.CLIENT_DATA_MAP.values():
            if entry.columns:
                self.assertIn(entry.erase.action, (cdm.Action.DELETE, cdm.Action.NULL_COLUMNS, cdm.Action.PSEUDONYMIZE), entry.table)

    def test_consumers_can_ask_what_to_do(self):
        erased = {e.table for e in cdm.entries_with_action('erase', cdm.Action.DELETE)}
        self.assertTrue({'client', 'reminder', 'reminder_consent', 'reminder_enrollment'} <= erased)
        self.assertEqual({e.table for e in cdm.entries_with_action('separation', cdm.Action.DELETE)},
                         {'booking', 'booking_staff_creation', 'reminder_consent', 'service_booking'})
        self.assertEqual(cdm.entries_with_action('separation', cdm.Action.NULL_COLUMNS), [])
        self.assertIn('booking', {e.table for e in cdm.exportable()})

    def test_no_decision_is_pending_any_more(self):
        self.assertEqual(cdm.pending_decisions(), [])  # #224 tomó la de las bajas de recordatorios: se seudonimizan


class TestTheGuardFails(unittest.TestCase):
    """El test existe para esto: una tabla nueva con datos de cliente sin registrar tiene que romperlo."""

    def test_a_new_table_with_an_email_is_reported(self):
        metadata = synthetic_metadata(('newsletter', [sa.Column('email', sa.String(70))]))
        self.assertTrue(any('`newsletter`' in p for p in cdm.problems(metadata)))

    def test_a_new_table_with_a_phone_is_reported(self):
        metadata = synthetic_metadata(('waitlist', [sa.Column('phone_number', sa.String(13))]))
        self.assertTrue(any('`waitlist`' in p for p in cdm.problems(metadata)))

    def test_a_new_table_linked_to_a_client_or_booking_is_reported(self):
        metadata = synthetic_metadata(('loyalty', [sa.Column('client_id', sa.Integer, sa.ForeignKey('client.id'))]),
                                      ('booking_note', [sa.Column('booking_id', sa.Integer, sa.ForeignKey('booking.id'))]))
        found = ' '.join(cdm.problems(metadata))
        self.assertIn('`loyalty`', found)
        self.assertIn('`booking_note`', found)

    def test_a_new_column_in_a_mapped_table_is_reported(self):
        copy = db.metadata.tables['booking'].to_metadata(sa.MetaData())  # copia: no se toca el metadata real
        copy.append_column(sa.Column('client_phone_backup', sa.String(13)))
        metadata = copy.metadata
        self.assertTrue(any('client_phone_backup' in p for p in cdm.problems(metadata)))

    def test_a_table_unrelated_to_clients_is_not_reported(self):
        metadata = synthetic_metadata(('holiday', [sa.Column('day', sa.Date)]))
        self.assertFalse([p for p in cdm.problems(metadata) if '`holiday`' in p])

    def test_a_stale_entry_is_reported(self):
        self.assertTrue(any('ya no existe' in p for p in cdm.problems(synthetic_metadata())))


class TestRuleValidation(unittest.TestCase):

    def entry(self, **changes):
        base = cdm.get('blocked_email')
        return cdm.ClientDataEntry(**{**base.__dict__, **changes})

    def problems_of(self, entry):
        return cdm._entry_problems(entry, db.metadata.tables[entry.table])

    def test_keep_without_a_reason_is_reported(self):
        bad = self.entry(separation=cdm.Rule(cdm.Action.KEEP))
        self.assertTrue(any('sin motivo' in p for p in self.problems_of(bad)))

    def test_nulling_a_column_that_does_not_accept_null_is_reported(self):
        bad = self.entry(erase=cdm.Rule(cdm.Action.NULL_COLUMNS, ('email_norm',)))
        self.assertTrue(any('no admite NULL' in p for p in self.problems_of(bad)))

    def test_an_erase_rule_that_misses_a_personal_column_is_reported(self):
        bad = self.entry(erase=cdm.Rule(cdm.Action.KEEP, reason='x'))
        self.assertTrue(any('no cubre' in p for p in self.problems_of(bad)))

    def test_an_unknown_column_is_reported(self):
        bad = self.entry(export=('email_norm', 'no_existe'))
        self.assertTrue(any('no_existe' in p for p in self.problems_of(bad)))


class TestDocumentation(unittest.TestCase):

    def test_the_doc_lists_every_table_of_the_map(self):
        with open(DOC, encoding='utf-8') as f:
            text = f.read()
        for table in list(cdm.CLIENT_DATA_MAP) + list(cdm.NOT_CLIENT_DATA):
            self.assertIn(f'`{table}`', text, f'docs/client-data-map.md no menciona la tabla {table}')


if __name__ == '__main__':
    unittest.main()
