"""Esquema de la telemetría técnica (#225, docs/telemetry.md): tablas `tel_*` en el almacén (`booking_dw`).

Como `helpers/WarehouseSchema.py`: SQLAlchemy Core con su propio `MetaData` (no usa `db.Model`), y de aquí sale el SQL de la migración
(`scripts/telemetry_schema_sql.py` → `docs/migrations/telemetry-M1-schema.sql`; un test comprueba que no divergen). Son tablas **estrechas y
planas** (la hora y las etiquetas son columnas simples) para que Grafana las lea directamente con su fuente MariaDB.

Reglas:

- **Ninguna etiqueta personal**: nada de IP, correo, teléfono, nombre, token ni `uuid`. La ruta es la plantilla (`/api/v1/booking/<int:booking_id>`,
  nunca la URL real) y `local_id` no es un dato personal. `FORBIDDEN_COLUMN_PARTS` lo vigila y un test lo comprueba sobre este esquema.
- `hour` es el **inicio de la hora en UTC** (los logs van en UTC); el informe la pasa a la zona horaria que se pida.
- El **histograma de latencia** son contadores por tramo fijo (`LATENCY_BUCKETS_MS`), no percentiles ya calculados: los contadores se suman
  entre horas y servidores y de la suma salen p50/p95/p99. Los nombres siguen a Prometheus (`requests`, `duration_ms_sum`, tramos `lat_le_<ms>`).
- Las tablas que salen de los logs se suman en cada pasada (`helpers/Telemetry.py` suma y avanza el desplazamiento en la misma transacción);
  las que salen de muestras (`tel_queue_hour`, `tel_health_hour`) agregan cada muestra a su hora.
"""
from sqlalchemy import BigInteger, Column, DateTime, Float, Index, Integer, MetaData, PrimaryKeyConstraint, String, Table

telemetry_metadata = MetaData()

# Límites superiores (ms) de los tramos de latencia; el último tramo (`lat_inf`) es «más de 5000 ms». Cambiarlos exige una migración y
# deja de ser comparable con las horas anteriores: por eso son constantes y un test comprueba que las columnas las siguen.
LATENCY_BUCKETS_MS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)
LATENCY_COLUMNS = tuple(f'lat_le_{ms}' for ms in LATENCY_BUCKETS_MS) + ('lat_inf',)

NO_LOCAL = '-'  # `local_id` de una petición sin local (públicas, fallback, bots): no puede ser NULL dentro de la clave

# Fragmentos de nombre de columna que delatan un dato personal o un secreto (el test los busca en todo el esquema)
FORBIDDEN_COLUMN_PARTS = ('phone', 'tlf', 'email', 'comment', 'client_name', 'ip', 'token', 'uuid', 'password', 'secret', 'user', 'address')

HOUR = lambda: Column('hour', DateTime, nullable=False)  # noqa: E731
SERVER = lambda: Column('server', String(40), nullable=False)  # noqa: E731
LOCAL = lambda: Column('local_id', String(32), nullable=False)  # noqa: E731
COUNT = lambda name: Column(name, BigInteger, nullable=False, default=0)  # noqa: E731
SUM = lambda name: Column(name, Float, nullable=False, default=0)  # noqa: E731

# Una fila por hora, servidor, local, ruta y método (de `http.request`).
tel_http_hour = Table(
    'tel_http_hour', telemetry_metadata,
    HOUR(), SERVER(), LOCAL(),
    Column('route', String(120), nullable=False),
    Column('method', String(8), nullable=False),
    COUNT('requests'),
    COUNT('status_2xx'), COUNT('status_3xx'), COUNT('status_4xx'), COUNT('status_5xx'),
    SUM('duration_ms_sum'),
    SUM('db_ms_sum'),
    COUNT('db_queries'),
    COUNT('response_bytes'),
    *[COUNT(name) for name in LATENCY_COLUMNS],
    PrimaryKeyConstraint('hour', 'server', 'local_id', 'route', 'method'),
    Index('ix_tel_http_local', 'local_id', 'hour'),
    Index('ix_tel_http_route', 'route', 'hour'),
)

# Reservas creadas y esperas del candado de reservas (Redis), por hora, servidor y local.
tel_booking_hour = Table(
    'tel_booking_hour', telemetry_metadata,
    HOUR(), SERVER(), LOCAL(),
    COUNT('created'),
    COUNT('lock_waited'),
    SUM('lock_wait_ms_sum'),
    COUNT('lock_timeouts'),
    COUNT('slot_conflicts'),
    PrimaryKeyConstraint('hour', 'server', 'local_id'),
    Index('ix_tel_booking_local', 'local_id', 'hour'),
)

# Tareas de Celery por hora, servidor y nombre de tarea (`task.finished`, `task.failed`, `task.retry`).
tel_task_hour = Table(
    'tel_task_hour', telemetry_metadata,
    HOUR(), SERVER(),
    Column('task', String(120), nullable=False),
    COUNT('runs'),
    COUNT('failures'),
    COUNT('retries'),
    SUM('duration_ms_sum'),
    SUM('duration_ms_max'),
    PrimaryKeyConstraint('hour', 'server', 'task'),
)

# Profundidad de cada cola de Celery, muestreada cada minuto y agregada a su hora.
tel_queue_hour = Table(
    'tel_queue_hour', telemetry_metadata,
    HOUR(), SERVER(),
    Column('queue', String(40), nullable=False),
    COUNT('samples'),
    COUNT('depth_sum'),
    COUNT('depth_max'),
    PrimaryKeyConstraint('hour', 'server', 'queue'),
)

# Estado de `/health` muestreado cada minuto (`ok`, `degraded`, `error`, `critical`), agregado a su hora.
tel_health_hour = Table(
    'tel_health_hour', telemetry_metadata,
    HOUR(), SERVER(),
    COUNT('samples'),
    COUNT('ok'), COUNT('degraded'), COUNT('error'), COUNT('critical'),
    PrimaryKeyConstraint('hour', 'server'),
)

# Hasta dónde se ha leído cada fichero de log (por servidor): la agregación continúa desde aquí, sin releer ni duplicar.
tel_log_offset = Table(
    'tel_log_offset', telemetry_metadata,
    SERVER(),
    Column('log_file', String(80), nullable=False),
    Column('bytes_read', BigInteger, nullable=False, default=0),
    Column('datetime_updated', DateTime, nullable=False),
    PrimaryKeyConstraint('server', 'log_file'),
)

# Series temporales (con `hour`) que purga `helpers/Purge.py` pasada `TELEMETRY_RETENTION_DAYS`; `tel_log_offset` no lo es
TIME_SERIES = (tel_http_hour, tel_booking_hour, tel_task_hour, tel_queue_hour, tel_health_hour)
# Tablas cuyas filas salen de leer los logs (las que borra y recalcula un reprocesado)
LOG_TABLES = (tel_http_hour, tel_booking_hour, tel_task_hour)
# Tablas de sumas: columnas que se suman al reprocesar o agregar una pasada, y las que guardan un máximo
MAX_COLUMNS = {'tel_task_hour': ('duration_ms_max',), 'tel_queue_hour': ('depth_max',)}


def forbidden_columns(metadata=telemetry_metadata):
    """Columnas cuyo nombre contiene un fragmento prohibido (debe ser vacío)."""
    found = []
    for table in metadata.tables.values():
        for column in table.columns:
            words = column.name.lower().split('_')
            if any(part in words if '_' not in part else part in column.name.lower() for part in FORBIDDEN_COLUMN_PARTS):
                found.append(f'{table.name}.{column.name}')
    return found
