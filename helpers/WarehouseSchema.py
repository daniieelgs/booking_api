"""Esquema del almacén de datos (#222, diseño en docs/warehouse.md).

SQLAlchemy Core con su propio `MetaData`: **no** usa `db.Model` ni `db.session`, porque el almacén es otro esquema (`booking_dw`) con su
propia conexión, pool y `max_statement_time`. El SQL de la migración sale de aquí (`scripts/warehouse_schema_sql.py`) y un test comprueba
que `docs/migrations/warehouse-M1-schema.sql` no diverge.

Reglas:

- **Ninguna columna personal** (nombre, teléfono, correo, comentario del cliente): `PERSONAL_COLUMN_PARTS` las prohíbe y un test lo
  comprueba sobre este esquema. La única referencia a una persona es `client_ref` (= `client.id`), seudónima mientras exista la ficha.
  Las columnas `name`/`last_name` de `dim_worker` son del empleado (otro interesado), no del cliente.
- `local_id` va en todas las tablas y primero en las claves: un negocio solo lee lo suyo y los índices cubren la consulta típica.
- Los resúmenes `sum_*` tienen grano **día** (salvo `sum_client_month` y `sum_period_clients`): el ETL reconstruye los días afectados por
  un lote, así que es idempotente. Semana, mes y año se obtienen sumando días al leer. `worker_id = 0` es «sin asignar» (no puede ser NULL en la clave).
"""
from sqlalchemy import (BigInteger, Boolean, CHAR, Column, Date, DateTime, Index, Integer, MetaData, Numeric, SmallInteger,
                        String, Table, PrimaryKeyConstraint)

warehouse_metadata = MetaData()

UNASSIGNED_WORKER = 0  # worker_id de «sin asignar» en las claves de los resúmenes

# Fragmentos de nombre de columna que delatan un dato personal del cliente (el test los busca en todo el esquema)
PERSONAL_COLUMN_PARTS = ('phone', 'tlf', 'email', 'comment', 'client_name', 'client_email', 'client_tlf')

LOCAL = lambda: Column('local_id', String(32), nullable=False)  # noqa: E731
PRICE = lambda name: Column(name, Numeric(12, 2), nullable=False, default=0)  # noqa: E731
COUNT = lambda name: Column(name, Integer, nullable=False, default=0)  # noqa: E731

etl_state = Table(
    'etl_state', warehouse_metadata,
    Column('name', String(40), primary_key=True),
    Column('value_dt', DateTime, nullable=True),
    Column('value_id', BigInteger, nullable=False, default=0),
    Column('datetime_updated', DateTime, nullable=False),
)

# ---- dimensiones -----------------------------------------------------------------------------------------------------------------
dim_service = Table(
    'dim_service', warehouse_metadata,
    Column('service_id', Integer, primary_key=True, autoincrement=False),
    LOCAL(),
    Column('name', String(45), nullable=False),
    Column('price', Numeric(12, 2), nullable=False),
    Column('duration_min', Integer, nullable=False),
    Column('datetime_updated', DateTime, nullable=False),
    Index('ix_dim_service_local', 'local_id'),
)

dim_worker = Table(
    'dim_worker', warehouse_metadata,
    Column('worker_id', Integer, primary_key=True, autoincrement=False),
    LOCAL(),
    Column('name', String(35), nullable=False),
    Column('last_name', String(70), nullable=True),
    Column('datetime_updated', DateTime, nullable=False),
    Index('ix_dim_worker_local', 'local_id'),
)

# El cliente solo como número (`client.id`): primera y última reserva activa. Sin nombre ni teléfono.
dim_client = Table(
    'dim_client', warehouse_metadata,
    LOCAL(),
    Column('client_ref', Integer, nullable=False),
    Column('first_booking_day', Date, nullable=False),
    Column('last_booking_day', Date, nullable=False),
    PrimaryKeyConstraint('local_id', 'client_ref'),
    Index('ix_dim_client_last', 'local_id', 'last_booking_day'),
)

# ---- hechos ----------------------------------------------------------------------------------------------------------------------
fact_booking = Table(
    'fact_booking', warehouse_metadata,
    LOCAL(),
    Column('booking_id', Integer, nullable=False),
    Column('datetime_init', DateTime, nullable=False),
    Column('datetime_end', DateTime, nullable=False),
    Column('day', Date, nullable=False),
    Column('weekday', SmallInteger, nullable=False),  # 0 = lunes
    Column('hour', SmallInteger, nullable=False),
    Column('worker_id', Integer, nullable=True),
    Column('status', CHAR(1), nullable=False),  # P, C, D, X, N (ausente, #249)
    Column('price', Numeric(12, 2), nullable=False),  # se congela al cerrar la reserva (D o X)
    Column('duration_min', Integer, nullable=False),
    Column('lead_minutes', Integer, nullable=True),  # cita menos creación; NULL si la creación es posterior o falta
    Column('reminder_consent', CHAR(1), nullable=False),  # A aceptó, D no aceptó, - sin dato
    Column('origin', CHAR(1), nullable=False, default='W', server_default='W'),  # quién creó la reserva: W web, S peluquero, O dueña, A admin (#248)
    Column('client_ref', Integer, nullable=True),
    Column('source_deleted', Boolean, nullable=False, default=False),  # la fila operacional se borró a mano
    Column('source_updated', DateTime, nullable=True),
    Column('datetime_synced', DateTime, nullable=False),
    PrimaryKeyConstraint('local_id', 'booking_id'),
    Index('ix_fact_booking_init', 'local_id', 'datetime_init'),
    Index('ix_fact_booking_day', 'local_id', 'day'),
    Index('ix_fact_booking_client', 'local_id', 'client_ref', 'datetime_init'),
)

fact_booking_service = Table(
    'fact_booking_service', warehouse_metadata,
    LOCAL(),
    Column('booking_id', Integer, nullable=False),
    Column('service_id', Integer, nullable=False),
    Column('price', Numeric(12, 2), nullable=False),
    Column('minutes', Integer, nullable=False),
    PrimaryKeyConstraint('local_id', 'booking_id', 'service_id'),
)

fact_reminder = Table(
    'fact_reminder', warehouse_metadata,
    Column('reminder_id', Integer, primary_key=True, autoincrement=False),
    LOCAL(),
    Column('booking_id', Integer, nullable=False),
    Column('day', Date, nullable=False),
    Column('channel', String(10), nullable=False),
    Column('status', String(10), nullable=False),
    Column('source_updated', DateTime, nullable=False),
    Index('ix_fact_reminder_day', 'local_id', 'day'),
    Index('ix_fact_reminder_booking', 'local_id', 'booking_id'),
)

# ---- resúmenes (los lee la API; los reconstruye el ETL por días afectados) -------------------------------------------------------
sum_day = Table(
    'sum_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('worker_id', Integer, nullable=False),
    COUNT('active'), COUNT('cancelled'), PRICE('revenue'), COUNT('minutes'),
    PrimaryKeyConstraint('local_id', 'day', 'worker_id'),
)
sum_hour = Table(
    'sum_hour', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('weekday', SmallInteger, nullable=False), Column('hour', SmallInteger, nullable=False),
    COUNT('bookings'), COUNT('minutes'),
    PrimaryKeyConstraint('local_id', 'day', 'hour'),
)
sum_service_day = Table(
    'sum_service_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('service_id', Integer, nullable=False),
    COUNT('bookings'), PRICE('revenue'), COUNT('minutes'),
    PrimaryKeyConstraint('local_id', 'day', 'service_id'),
)
sum_status_day = Table(
    'sum_status_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('status', CHAR(1), nullable=False), COUNT('bookings'),
    PrimaryKeyConstraint('local_id', 'day', 'status'),
)
sum_worker_service_day = Table(
    'sum_worker_service_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('worker_id', Integer, nullable=False), Column('service_id', Integer, nullable=False),
    COUNT('bookings'), PRICE('revenue'),
    PrimaryKeyConstraint('local_id', 'day', 'worker_id', 'service_id'),
)
sum_service_pair_day = Table(
    'sum_service_pair_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('service_a', Integer, nullable=False), Column('service_b', Integer, nullable=False),
    COUNT('bookings'),  # service_a < service_b
    PrimaryKeyConstraint('local_id', 'day', 'service_a', 'service_b'),
)
sum_capacity_day = Table(
    'sum_capacity_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('worker_id', Integer, nullable=False), COUNT('minutes'),
    PrimaryKeyConstraint('local_id', 'day', 'worker_id'),
)
sum_reminder_day = Table(
    'sum_reminder_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('channel', String(10), nullable=False), Column('status', String(10), nullable=False),
    COUNT('reminders'),
    PrimaryKeyConstraint('local_id', 'day', 'channel', 'status'),
)
sum_consent_day = Table(
    'sum_consent_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('consent', CHAR(1), nullable=False), COUNT('bookings'),
    PrimaryKeyConstraint('local_id', 'day', 'consent'),
)
sum_origin_day = Table(
    'sum_origin_day', warehouse_metadata,
    LOCAL(), Column('day', Date, nullable=False), Column('origin', CHAR(1), nullable=False), COUNT('bookings'), PRICE('revenue'),  # solo reservas activas
    PrimaryKeyConstraint('local_id', 'day', 'origin'),
)
sum_client_month = Table(
    'sum_client_month', warehouse_metadata,
    LOCAL(), Column('month', Date, nullable=False), Column('client_ref', Integer, nullable=False),
    COUNT('bookings'), PRICE('revenue'),
    PrimaryKeyConstraint('local_id', 'month', 'client_ref'),
)
# Clientes distintos, nuevos y recurrentes de un mes o un año **congelados** al cerrarlo: borrar clientes después no los cambia.
sum_period_clients = Table(
    'sum_period_clients', warehouse_metadata,
    LOCAL(), Column('period', CHAR(1), nullable=False),  # M mes, Y año
    Column('period_start', Date, nullable=False),
    COUNT('distinct_clients'), COUNT('new_clients'), COUNT('repeat_clients'),
    Column('frozen_at', DateTime, nullable=False),
    PrimaryKeyConstraint('local_id', 'period', 'period_start'),
)

# Tablas que se reconstruyen por (local, día) desde `fact_booking`
DAY_SUMMARIES = (sum_day, sum_hour, sum_service_day, sum_status_day, sum_worker_service_day, sum_service_pair_day, sum_consent_day, sum_origin_day)


def personal_columns():
    """Columnas del esquema cuyo nombre parece un dato personal del cliente (debe estar vacío)."""
    return [(t.name, c.name) for t in warehouse_metadata.sorted_tables for c in t.columns
            if any(part in c.name.lower() for part in PERSONAL_COLUMN_PARTS)]
