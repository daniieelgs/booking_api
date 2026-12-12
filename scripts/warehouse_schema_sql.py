"""Genera el SQL (MariaDB) del esquema del almacén a partir de `helpers/WarehouseSchema.py` (#222).

    python scripts/warehouse_schema_sql.py            # imprime el SQL
    python scripts/warehouse_schema_sql.py --write    # reescribe docs/migrations/warehouse-M1-schema.sql

Un test comprueba que el fichero versionado coincide con la salida de este script, así el esquema y la migración no divergen.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.dialects import mysql  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

from helpers.WarehouseSchema import warehouse_metadata  # noqa: E402

TARGET = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'migrations', 'warehouse-M1-schema.sql')

HEADER = """-- M1 · Almacén de datos (#222): esquema `booking_dw` en la misma MariaDB. GENERADO por scripts/warehouse_schema_sql.py: no se edita a mano.
-- MariaDB 10.5. Idempotente (IF NOT EXISTS). Aditivo: el código antiguo del otro servidor lo ignora.
-- Lo aplica el dueño con una cuenta con permisos de DDL, antes de activar WAREHOUSE_ENABLED. El usuario `booking` (el de la API) necesita
-- acceso al esquema; sustituye <usuario> por el nombre real y no lo pegues con contraseñas en ningún sitio:
--   GRANT SELECT, INSERT, UPDATE, DELETE ON booking_dw.* TO '<usuario>'@'%';

CREATE DATABASE IF NOT EXISTS booking_dw CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE booking_dw;

"""

FOOTER = """
-- Reversión: DROP DATABASE booking_dw; (con aprobación del dueño y backup). Es seguro: el almacén se reconstruye desde `booking` con el backfill.
"""


def render() -> str:
    dialect = mysql.dialect()
    parts = [HEADER]
    for table in warehouse_metadata.sorted_tables:
        ddl = str(CreateTable(table, if_not_exists=True).compile(dialect=dialect)).strip()
        parts.append(ddl + ';')
        for index in sorted(table.indexes, key=lambda i: i.name):
            parts.append(str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect)).strip() + ';')
        parts.append('')
    parts.append(FOOTER)
    return '\n'.join(line.rstrip() for line in '\n'.join(parts).split('\n'))


if __name__ == '__main__':
    sql = render()
    if '--write' in sys.argv:
        with open(TARGET, 'w', encoding='utf-8', newline='\n') as f:
            f.write(sql)
        print(f'written {TARGET}')
    else:
        print(sql)
