"""Genera el SQL (MariaDB) de la telemetría técnica (tablas `tel_*` del almacén) a partir de `helpers/TelemetrySchema.py` (#225).

    python scripts/telemetry_schema_sql.py            # imprime el SQL
    python scripts/telemetry_schema_sql.py --write    # reescribe docs/migrations/telemetry-M1-schema.sql

Un test comprueba que el fichero versionado coincide con la salida de este script, así el esquema y la migración no divergen.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.dialects import mysql  # noqa: E402
from sqlalchemy.schema import CreateIndex, CreateTable  # noqa: E402

from helpers.TelemetrySchema import telemetry_metadata  # noqa: E402

TARGET = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'docs', 'migrations', 'telemetry-M1-schema.sql')

HEADER = """-- M1 · Telemetría técnica (#225): tablas `tel_*` en el esquema `booking_dw` (el del almacén). GENERADO por scripts/telemetry_schema_sql.py: no se edita a mano.
-- MariaDB 10.5. Idempotente (IF NOT EXISTS). Aditivo: el código antiguo del otro servidor lo ignora. Requiere `warehouse-M1-schema.sql` aplicado (crea el esquema).
-- Sin datos personales: ni IP, ni correo, ni teléfono, ni nombres, ni tokens (docs/telemetry.md). El usuario de la API ya tiene permisos sobre `booking_dw.*`.

USE booking_dw;

"""

FOOTER = """
-- Reversión: DROP TABLE tel_http_hour, tel_booking_hour, tel_task_hour, tel_queue_hour, tel_health_hour, tel_log_offset; (con aprobación del dueño).
-- Es seguro: nada depende de ellas y la agregación vuelve a leer los logs que aún existan (90 días) con `scripts/telemetry_aggregate.py`.
"""


def render() -> str:
    dialect = mysql.dialect()
    parts = [HEADER]
    for table in telemetry_metadata.sorted_tables:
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
