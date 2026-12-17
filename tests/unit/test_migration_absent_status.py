"""Regresión: la migración del estado «Ausente» debe indicar el `id` (status.id no es AUTO_INCREMENT)."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as f:
        return f.read()


def test_status_table_has_no_autoincrement_id():
    init = _read('db', 'init.sql')
    block = re.search(r'CREATE TABLE status\((.*?)\);', init, re.S).group(1)
    assert 'AUTO_INCREMENT' not in block.upper()


def test_absent_migration_inserts_explicit_id_matching_init_sql():
    sql = _read('docs', 'migrations', 'bookings-M1-absent-status.sql')
    stmt = re.search(r'INSERT INTO status \((.*?)\)\s*SELECT (\d+),', sql, re.S)
    assert stmt, 'la migración debe insertar con la columna id explícita'
    assert [c.strip() for c in stmt.group(1).split(',')][0] == 'id'
    init = _read('db', 'init.sql')
    assert re.search(r"INSERT INTO status \(id, status, name\) VALUES \(%s, 'N'," % stmt.group(2), init)
