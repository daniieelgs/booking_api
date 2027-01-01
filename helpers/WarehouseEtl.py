"""ETL del almacén de datos (#222, diseño en docs/warehouse.md): copia los hechos de las reservas a `booking_dw` sin datos personales.

Propiedades que se mantienen:

- **Incremental e idempotente.** Marca de avance = `(booking.datetime_updated, booking.id)` en `etl_state`. Cada ejecución reprocesa un margen
  (`WAREHOUSE_OVERLAP_MINUTES`) por detrás de la marca, así que una transacción lenta que confirmó tarde no se pierde; reprocesar es inocuo
  porque todo se escribe con `upsert` por clave natural `(local_id, booking_id)` y los resúmenes se reconstruyen por días afectados.
- **Backfill inicial por `id`** (la primera vez, sin marca): recorre `booking` por lotes y guarda el avance; si se corta, continúa. Al acabar,
  la marca incremental queda en el máximo de `datetime_updated` observado **antes** de empezar, así lo que cambió mientras tanto se reprocesa.
- **Lotes pequeños** (`WAREHOUSE_BATCH`), un commit por lote en el almacén, solo `SELECT` sobre la base operacional con `max_statement_time`
  y una pausa entre lotes. No bloquea `booking`.
- **Sin datos personales.** Se lee `client_id` pero nunca nombre, teléfono, correo ni comentario (ni siquiera se seleccionan). El único
  vínculo con una persona es `client_ref` (= `client.id`).
- **Precio:** el guardado en cada línea de la reserva (`service_booking.price`, #340). **Precio y duración se congelan** en el hecho cuando la
  reserva se cierra (`D`, `X` o `N`).
- **Verificación para borrar** (#220): `verified_booking_ids` dice qué reservas ya tienen su hecho copiado y coincidente.
- **`dry_run=True` solo cuenta** lo pendiente; no escribe nada.

La base operacional se lee con `db.session`; el almacén se escribe con su propio `Engine` (`warehouse_engine()`), con pool y tope de consulta propios.
"""
import contextlib
import datetime
import time
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import and_, create_engine, delete, event, func, insert, or_, select, text

import globals as g
from db import db
from globals import log
from helpers.DatetimeHelper import now as local_now
from helpers.WarehouseSchema import (DAY_SUMMARIES, UNASSIGNED_WORKER, dim_client, dim_service, dim_worker, etl_state, fact_booking,
                                     fact_booking_service, fact_reminder, sum_capacity_day, sum_client_month, sum_consent_day, sum_day, sum_origin_day,
                                     sum_hour, sum_period_clients, sum_reminder_day, sum_service_day, sum_service_pair_day,
                                     sum_status_day, sum_worker_service_day, warehouse_metadata)
from models.booking import BookingModel
from models.closed import ClosedModel
from models.local import LocalModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from models.timetable import TimetableModel
from models.weekday import WeekdayModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel

CLOSED_STATUSES = ('D', 'X', 'N')  # a partir de aquí precio y duración quedan congelados
CANCELLED = 'X'
ABSENT = 'N'  # «Ausente» (#249): no es actividad ni ingreso; sí cuenta en el estado y en `fact_booking` (ingreso perdido)
NOT_ACTIVE = (CANCELLED, ABSENT)
FREEZE_GRACE_DAYS = 7  # un mes o año se congela cuando terminó hace más de estos días
CAPACITY_AHEAD_DAYS = 60  # la capacidad (horario) se calcula hasta estos días por delante
CAPACITY_BEHIND_DAYS = 7  # y se refresca estos días por detrás (más atrás es historia y no cambia)
IN_CHUNK = 400  # tamaño máximo de un `IN (...)`

BOOKING_MARK = 'booking'
BOOKING_BACKFILL_MARK = 'booking_backfill'
REMINDER_MARK = 'reminder'


# --------------------------------------------------------------------------------------------------------------------
# Conexión al almacén
# --------------------------------------------------------------------------------------------------------------------

_engine = None


def warehouse_engine():
    """`Engine` del almacén (URI de `WAREHOUSE_DATABASE_URI`), con pool pequeño y `max_statement_time`. `None` si no hay URI."""
    global _engine
    if _engine is None and g.WAREHOUSE_DATABASE_URI:
        options = {'pool_pre_ping': True}
        if g.WAREHOUSE_DATABASE_URI.startswith(('mysql', 'mariadb')):
            options.update(pool_size=g.DB_POOL_SIZE or 2, max_overflow=g.DB_MAX_OVERFLOW if g.DB_MAX_OVERFLOW is not None else 1,
                           isolation_level='READ COMMITTED')
        _engine = create_engine(g.WAREHOUSE_DATABASE_URI, **options)
        if _engine.dialect.name in ('mysql', 'mariadb') and g.WAREHOUSE_STATEMENT_TIMEOUT_S:
            @event.listens_for(_engine, 'connect')
            def _set_timeout(dbapi_conn, _record):
                cursor = dbapi_conn.cursor()
                cursor.execute(f'SET SESSION max_statement_time = {int(g.WAREHOUSE_STATEMENT_TIMEOUT_S)}')
                cursor.close()
    return _engine


def create_schema(engine) -> None:
    """Crea las tablas que falten (tests y arranque en desarrollo; en producción lo hace la migración SQL)."""
    warehouse_metadata.create_all(engine)


def upsert(conn, table, rows: List[dict]) -> None:
    """INSERT ... ON DUPLICATE KEY UPDATE / ON CONFLICT DO UPDATE por la clave primaria de `table`. Idempotente."""
    if not rows:
        return
    pk = [c.name for c in table.primary_key.columns]
    dialect = conn.dialect.name
    for i in range(0, len(rows), IN_CHUNK):
        chunk = rows[i:i + IN_CHUNK]
        if dialect == 'sqlite':
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
            stmt = dialect_insert(table).values(chunk)
            update = {c.name: stmt.excluded[c.name] for c in table.columns if c.name not in pk}
            stmt = stmt.on_conflict_do_update(index_elements=pk, set_=update) if update else stmt.on_conflict_do_nothing()
        else:
            from sqlalchemy.dialects.mysql import insert as dialect_insert
            stmt = dialect_insert(table).values(chunk)
            update = {c.name: stmt.inserted[c.name] for c in table.columns if c.name not in pk}
            stmt = stmt.on_duplicate_key_update(**update) if update else stmt.prefix_with('IGNORE')
        conn.execute(stmt)


def _chunks(values: Iterable, size: int = IN_CHUNK):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i:i + size]


# --------------------------------------------------------------------------------------------------------------------
# Resultado
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class EtlStats:
    bookings: int = 0              # reservas copiadas (o por copiar, en dry-run)
    skipped_no_local: int = 0      # sin trabajador ni servicio: no se sabe de qué local son
    reminders: int = 0
    reminders_orphan: int = 0      # recordatorio cuya reserva aún no está en el almacén (se reintenta en el margen)
    days_rebuilt: int = 0
    reconciled_deleted: int = 0    # reservas borradas a mano en el origen y marcadas canceladas
    periods_frozen: int = 0
    batches: int = 0
    backfill: bool = False
    dry_run: bool = False
    duration_ms: int = 0
    notes: List[str] = field(default_factory=list)

    def summary(self) -> dict:
        return dict(self.__dict__)


# --------------------------------------------------------------------------------------------------------------------
# Marcas de avance
# --------------------------------------------------------------------------------------------------------------------

def _get_mark(conn, name) -> Tuple[Optional[datetime.datetime], int]:
    row = conn.execute(select(etl_state.c.value_dt, etl_state.c.value_id).where(etl_state.c.name == name)).first()
    return (row[0], int(row[1])) if row else (None, 0)


def _set_mark(conn, name, value_dt, value_id) -> None:
    upsert(conn, etl_state, [{'name': name, 'value_dt': value_dt, 'value_id': int(value_id), 'datetime_updated': datetime.datetime.utcnow()}])


def _del_mark(conn, name) -> None:
    conn.execute(delete(etl_state).where(etl_state.c.name == name))


# --------------------------------------------------------------------------------------------------------------------
# Lectura de la base operacional (solo columnas no personales)
# --------------------------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _operational_guard():
    """En MariaDB, `max_statement_time` en la sesión operacional durante el ETL (una consulta lenta se aborta, no ocupa la BD compartida)."""
    timeout = max(0, int(g.WAREHOUSE_STATEMENT_TIMEOUT_S))
    mysql = db.engine.dialect.name in ('mysql', 'mariadb')
    if mysql and timeout:
        db.session.execute(text(f'SET SESSION max_statement_time = {timeout}'))
    try:
        yield
    finally:
        if mysql and timeout:
            try:
                db.session.execute(text('SET SESSION max_statement_time = DEFAULT'))
            except Exception:
                pass
        db.session.rollback()  # solo se lee: no deja transacción abierta


class _Catalog:
    """Resuelve el local de una reserva y datos del catálogo, con caché durante una ejecución."""

    def __init__(self):
        self.status_letter = {sid: letter for sid, letter in db.session.query(StatusModel.id, StatusModel.status).all()}
        self._worker_local: Dict[int, Optional[str]] = {}
        self._services: Dict[int, Tuple[str, str, float, int]] = {}

    def load_workers(self, worker_ids: Set[int]):
        missing = [w for w in worker_ids if w not in self._worker_local]
        for chunk in _chunks(missing):
            rows = (db.session.query(WorkGroupWorkerModel.worker_id, WorkGroupModel.local_id)
                    .join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
                    .filter(WorkGroupWorkerModel.worker_id.in_(chunk)).order_by(WorkGroupWorkerModel.id).all())
            for worker_id, local_id in rows:
                self._worker_local.setdefault(worker_id, local_id)
            for worker_id in chunk:
                self._worker_local.setdefault(worker_id, None)

    def load_services(self, service_ids: Set[int]):
        missing = [s for s in service_ids if s not in self._services]
        for chunk in _chunks(missing):
            for sid, name, price, duration, local_id in (db.session.query(ServiceModel.id, ServiceModel.name, ServiceModel.price,
                                                                          ServiceModel.duration, WorkGroupModel.local_id)
                                                         .join(WorkGroupModel, WorkGroupModel.id == ServiceModel.work_group_id)
                                                         .filter(ServiceModel.id.in_(chunk)).all()):
                self._services[sid] = (local_id, name, float(price), int(duration))

    def worker_local(self, worker_id):
        return self._worker_local.get(worker_id)

    def service(self, service_id):
        return self._services.get(service_id)


def _fetch_bookings_after(cursor_dt, cursor_id, limit):
    """Reservas con `(datetime_updated, id)` posterior al cursor, en orden, sin columnas personales."""
    q = db.session.query(BookingModel.id, BookingModel.datetime_init, BookingModel.datetime_end, BookingModel.status_id, BookingModel.worker_id,
                         BookingModel.client_id, BookingModel.datetime_created, BookingModel.datetime_updated, BookingModel.origin)
    if cursor_dt is not None:
        q = q.filter(or_(BookingModel.datetime_updated > cursor_dt, and_(BookingModel.datetime_updated == cursor_dt, BookingModel.id > cursor_id)))
    return q.order_by(BookingModel.datetime_updated, BookingModel.id).limit(limit).all()


def _fetch_bookings_by_id(after_id, limit):
    return (db.session.query(BookingModel.id, BookingModel.datetime_init, BookingModel.datetime_end, BookingModel.status_id, BookingModel.worker_id,
                             BookingModel.client_id, BookingModel.datetime_created, BookingModel.datetime_updated, BookingModel.origin)
            .filter(BookingModel.id > after_id).order_by(BookingModel.id).limit(limit).all())


# --------------------------------------------------------------------------------------------------------------------
# Transformación de un lote de reservas
# --------------------------------------------------------------------------------------------------------------------

def _consent_letter(accepted) -> str:
    return '-' if accepted is None else ('A' if accepted else 'D')


def _weekday(day: datetime.date) -> int:
    return day.weekday()


def _process_bookings(conn, catalog: _Catalog, rows, stats: EtlStats):
    """Convierte un lote de reservas en hechos y los escribe. Devuelve los `(local, día)` y `(local, cliente)` afectados."""
    ids = [r.id for r in rows]
    catalog.load_workers({r.worker_id for r in rows if r.worker_id})

    services_of: Dict[int, List[int]] = defaultdict(list)
    booked_price: Dict[Tuple[int, int], float] = {}
    for chunk in _chunks(ids):
        for booking_id, service_id, price in (db.session.query(ServiceBookingModel.booking_id, ServiceBookingModel.service_id, ServiceBookingModel.price)
                                              .filter(ServiceBookingModel.booking_id.in_(chunk)).order_by(ServiceBookingModel.id).all()):
            services_of[booking_id].append(service_id)
            if price is not None:
                booked_price[(booking_id, service_id)] = float(price)
    catalog.load_services({s for ss in services_of.values() for s in ss})

    consent: Dict[int, bool] = {}
    for chunk in _chunks(ids):
        for booking_id, accepted in (db.session.query(ReminderConsentModel.booking_id, ReminderConsentModel.accepted)
                                     .filter(ReminderConsentModel.booking_id.in_(chunk)).all()):
            consent[booking_id] = bool(accepted)

    existing = {}
    for chunk in _chunks(ids):
        for row in conn.execute(select(fact_booking.c.booking_id, fact_booking.c.local_id, fact_booking.c.status, fact_booking.c.price,
                                       fact_booking.c.duration_min, fact_booking.c.day, fact_booking.c.client_ref)
                                .where(fact_booking.c.booking_id.in_(chunk))):
            existing[row.booking_id] = row

    now = datetime.datetime.utcnow()
    facts, service_rows, replace_services = [], [], []
    days: Set[Tuple[str, datetime.date]] = set()
    clients: Set[Tuple[str, int]] = set()
    dims_services: Set[int] = set()

    for r in rows:
        service_ids = services_of.get(r.id, [])
        local_id = catalog.worker_local(r.worker_id) if r.worker_id else None
        if local_id is None:
            for sid in service_ids:
                info = catalog.service(sid)
                if info:
                    local_id = info[0]
                    break
        if local_id is None:
            stats.skipped_no_local += 1
            continue

        old = existing.get(r.id)
        status = catalog.status_letter.get(r.status_id, '?')
        frozen = old is not None and old.status in CLOSED_STATUSES
        minutes = max(0, int((r.datetime_end - r.datetime_init).total_seconds() // 60))
        if frozen:
            price, duration = float(old.price), int(old.duration_min)
        else:
            # El precio es el de la línea (#340); `dim_service` guarda el vigente del catálogo.
            price = round(sum(booked_price.get((r.id, s), catalog.service(s)[2]) for s in service_ids if catalog.service(s)), 2)
            duration = minutes
            replace_services.append(r.id)
            for sid in service_ids:
                info = catalog.service(sid)
                if info:
                    service_rows.append({'local_id': local_id, 'booking_id': r.id, 'service_id': sid,
                                         'price': round(booked_price.get((r.id, sid), info[2]), 2), 'minutes': info[3]})
                    dims_services.add(sid)
        lead = None
        if r.datetime_created and r.datetime_created < r.datetime_init:
            lead = int((r.datetime_init - r.datetime_created).total_seconds() // 60)

        day = r.datetime_init.date()
        facts.append({
            'local_id': local_id, 'booking_id': r.id, 'datetime_init': r.datetime_init, 'datetime_end': r.datetime_end, 'day': day,
            'weekday': _weekday(day), 'hour': r.datetime_init.hour, 'worker_id': r.worker_id, 'status': status, 'price': price,
            'duration_min': duration, 'lead_minutes': lead, 'reminder_consent': _consent_letter(consent.get(r.id)), 'origin': r.origin or 'W',
            'client_ref': r.client_id, 'source_deleted': False, 'source_updated': r.datetime_updated, 'datetime_synced': now,
        })
        days.add((local_id, day))
        if r.client_id:
            clients.add((local_id, r.client_id))
        if old is not None:
            days.add((old.local_id, old.day))
            if old.client_ref:
                clients.add((old.local_id, old.client_ref))

    if replace_services:
        for chunk in _chunks(replace_services):
            conn.execute(delete(fact_booking_service).where(fact_booking_service.c.booking_id.in_(chunk)))
    upsert(conn, fact_booking, facts)
    upsert(conn, fact_booking_service, service_rows)
    _upsert_dimensions(conn, catalog, {f['worker_id'] for f in facts if f['worker_id']}, dims_services)
    stats.bookings += len(facts)
    return days, clients


def _upsert_dimensions(conn, catalog: _Catalog, worker_ids: Set[int], service_ids: Set[int]):
    now = datetime.datetime.utcnow()
    if worker_ids:
        rows = []
        for chunk in _chunks(worker_ids):
            for w in db.session.query(WorkerModel.id, WorkerModel.name, WorkerModel.last_name).filter(WorkerModel.id.in_(chunk)).all():
                local_id = catalog.worker_local(w.id)
                if local_id:
                    rows.append({'worker_id': w.id, 'local_id': local_id, 'name': w.name, 'last_name': w.last_name, 'datetime_updated': now})
        upsert(conn, dim_worker, rows)
    if service_ids:
        rows = []
        for sid in service_ids:
            info = catalog.service(sid)
            if info:
                rows.append({'service_id': sid, 'local_id': info[0], 'name': info[1], 'price': round(info[2], 2), 'duration_min': info[3], 'datetime_updated': now})
        upsert(conn, dim_service, rows)


# --------------------------------------------------------------------------------------------------------------------
# Resúmenes (se reconstruyen por días afectados)
# --------------------------------------------------------------------------------------------------------------------

def rebuild_days(conn, days: Set[Tuple[str, datetime.date]]) -> int:
    """Reconstruye los resúmenes diarios de cada `(local, día)` desde `fact_booking`. Idempotente: borra y vuelve a calcular esos días."""
    by_local: Dict[str, Set[datetime.date]] = defaultdict(set)
    for local_id, day in days:
        by_local[local_id].add(day)
    total = 0
    for local_id, local_days in by_local.items():
        for chunk in _chunks(sorted(local_days), 200):
            _rebuild_chunk(conn, local_id, chunk)
            total += len(chunk)
    return total


def _rebuild_chunk(conn, local_id: str, days: List[datetime.date]):
    facts = conn.execute(select(fact_booking.c.booking_id, fact_booking.c.day, fact_booking.c.hour, fact_booking.c.weekday, fact_booking.c.worker_id,
                                fact_booking.c.status, fact_booking.c.price, fact_booking.c.duration_min, fact_booking.c.reminder_consent, fact_booking.c.origin)
                         .where(and_(fact_booking.c.local_id == local_id, fact_booking.c.day.in_(days)))).all()
    by_booking = {f.booking_id: f for f in facts}
    services: Dict[int, List] = defaultdict(list)
    for chunk in _chunks(by_booking):
        for s in conn.execute(select(fact_booking_service.c.booking_id, fact_booking_service.c.service_id, fact_booking_service.c.price,
                                     fact_booking_service.c.minutes)
                              .where(and_(fact_booking_service.c.local_id == local_id, fact_booking_service.c.booking_id.in_(chunk)))):
            services[s.booking_id].append(s)

    d_day = defaultdict(lambda: {'active': 0, 'cancelled': 0, 'revenue': 0.0, 'minutes': 0})
    d_hour = defaultdict(lambda: {'bookings': 0, 'minutes': 0, 'weekday': 0})
    d_service = defaultdict(lambda: {'bookings': 0, 'revenue': 0.0, 'minutes': 0})
    d_status = defaultdict(int)
    d_ws = defaultdict(lambda: {'bookings': 0, 'revenue': 0.0})
    d_pair = defaultdict(int)
    d_consent = defaultdict(int)
    d_origin = defaultdict(lambda: {'bookings': 0, 'revenue': 0.0})

    for f in facts:
        worker = f.worker_id or UNASSIGNED_WORKER
        d_status[(f.day, f.status)] += 1
        agg = d_day[(f.day, worker)]
        if f.status == CANCELLED:
            agg['cancelled'] += 1
            continue
        if f.status == ABSENT:  # cuenta en `sum_status_day` (arriba) y en `fact_booking`, pero no como reserva activa ni ingreso
            continue
        agg['active'] += 1
        agg['revenue'] += float(f.price)
        agg['minutes'] += f.duration_min
        h = d_hour[(f.day, f.hour)]
        h['bookings'] += 1
        h['minutes'] += f.duration_min
        h['weekday'] = f.weekday
        d_consent[(f.day, f.reminder_consent)] += 1
        o = d_origin[(f.day, f.origin)]
        o['bookings'] += 1
        o['revenue'] += float(f.price)
        ids = []
        for s in services.get(f.booking_id, []):
            sv = d_service[(f.day, s.service_id)]
            sv['bookings'] += 1
            sv['revenue'] += float(s.price)
            sv['minutes'] += s.minutes
            ws = d_ws[(f.day, worker, s.service_id)]
            ws['bookings'] += 1
            ws['revenue'] += float(s.price)
            ids.append(s.service_id)
        for a, b in combinations(sorted(set(ids)), 2):
            d_pair[(f.day, a, b)] += 1

    for table in DAY_SUMMARIES:
        conn.execute(delete(table).where(and_(table.c.local_id == local_id, table.c.day.in_(days))))
    L = {'local_id': local_id}
    conn.execute(insert(sum_day), [{**L, 'day': d, 'worker_id': w, **v, 'revenue': round(v['revenue'], 2)} for (d, w), v in d_day.items()]) if d_day else None
    conn.execute(insert(sum_hour), [{**L, 'day': d, 'hour': h, **v} for (d, h), v in d_hour.items()]) if d_hour else None
    conn.execute(insert(sum_service_day), [{**L, 'day': d, 'service_id': s, **v, 'revenue': round(v['revenue'], 2)} for (d, s), v in d_service.items()]) if d_service else None
    conn.execute(insert(sum_status_day), [{**L, 'day': d, 'status': st, 'bookings': n} for (d, st), n in d_status.items()]) if d_status else None
    conn.execute(insert(sum_worker_service_day), [{**L, 'day': d, 'worker_id': w, 'service_id': s, **v, 'revenue': round(v['revenue'], 2)}
                                                  for (d, w, s), v in d_ws.items()]) if d_ws else None
    conn.execute(insert(sum_service_pair_day), [{**L, 'day': d, 'service_a': a, 'service_b': b, 'bookings': n} for (d, a, b), n in d_pair.items()]) if d_pair else None
    conn.execute(insert(sum_consent_day), [{**L, 'day': d, 'consent': c, 'bookings': n} for (d, c), n in d_consent.items()]) if d_consent else None
    conn.execute(insert(sum_origin_day), [{**L, 'day': d, 'origin': o, **v, 'revenue': round(v['revenue'], 2)} for (d, o), v in d_origin.items()]) if d_origin else None


def rebuild_clients(conn, clients: Set[Tuple[str, int]], months: Set[Tuple[str, datetime.date]]):
    """`dim_client` (primera y última reserva activa) y `sum_client_month` de los clientes y meses afectados."""
    for local_id, client_ref in clients:
        first, last = conn.execute(select(func.min(fact_booking.c.day), func.max(fact_booking.c.day))
                                   .where(and_(fact_booking.c.local_id == local_id, fact_booking.c.client_ref == client_ref,
                                               fact_booking.c.status.notin_(NOT_ACTIVE)))).one()
        if first is None:
            conn.execute(delete(dim_client).where(and_(dim_client.c.local_id == local_id, dim_client.c.client_ref == client_ref)))
        else:
            upsert(conn, dim_client, [{'local_id': local_id, 'client_ref': client_ref, 'first_booking_day': first, 'last_booking_day': last}])
    for local_id, month in months:
        end = _next_month(month)
        conn.execute(delete(sum_client_month).where(and_(sum_client_month.c.local_id == local_id, sum_client_month.c.month == month)))
        rows = conn.execute(select(fact_booking.c.client_ref, func.count(), func.sum(fact_booking.c.price))
                            .where(and_(fact_booking.c.local_id == local_id, fact_booking.c.day >= month, fact_booking.c.day < end,
                                        fact_booking.c.status.notin_(NOT_ACTIVE), fact_booking.c.client_ref.is_not(None)))
                            .group_by(fact_booking.c.client_ref)).all()
        if rows:
            conn.execute(insert(sum_client_month), [{'local_id': local_id, 'month': month, 'client_ref': ref, 'bookings': n, 'revenue': round(float(rev or 0), 2)}
                                                     for ref, n, rev in rows])


def _month_start(day: datetime.date) -> datetime.date:
    return day.replace(day=1)


def _next_month(month: datetime.date) -> datetime.date:
    return datetime.date(month.year + (month.month == 12), month.month % 12 + 1, 1)


# --------------------------------------------------------------------------------------------------------------------
# Capacidad (horario menos días cerrados)
# --------------------------------------------------------------------------------------------------------------------

def _minutes(t: datetime.time) -> int:
    return t.hour * 60 + t.minute


def refresh_capacity(conn, local_id: str, start: datetime.date, end: datetime.date) -> int:
    """Minutos de apertura por trabajador y día en `[start, end]`: horario del local menos los tramos cerrados. Usa el horario y los
    trabajadores **actuales** (no hay histórico de horarios): por eso los días pasados solo se recalculan dentro de un margen corto."""
    weekdays = {wid: short for wid, short in db.session.query(WeekdayModel.id, WeekdayModel.weekday).all()}
    intervals: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    for t in db.session.query(TimetableModel).filter(TimetableModel.local_id == local_id).all():
        intervals[weekdays.get(t.weekday_id)].append((_minutes(t.opening_time), _minutes(t.closing_time)))
    workers = [w for (w,) in db.session.query(WorkGroupWorkerModel.worker_id).join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
               .filter(WorkGroupModel.local_id == local_id).distinct().all()]
    closed = db.session.query(ClosedModel.datetime_init, ClosedModel.datetime_end).filter(
        ClosedModel.local_id == local_id, ClosedModel.datetime_end >= datetime.datetime.combine(start, datetime.time.min),
        ClosedModel.datetime_init <= datetime.datetime.combine(end, datetime.time.max)).all()

    rows, day = [], start
    while day <= end:
        open_intervals = intervals.get(g.WEEK_DAYS[day.weekday()], [])
        total = 0
        for opening, closing in open_intervals:
            span = closing - opening
            for c_init, c_end in closed:
                lo = max(c_init, datetime.datetime.combine(day, datetime.time.min) + datetime.timedelta(minutes=opening))
                hi = min(c_end, datetime.datetime.combine(day, datetime.time.min) + datetime.timedelta(minutes=closing))
                if hi > lo:
                    span -= int((hi - lo).total_seconds() // 60)
            total += max(0, span)
        for worker_id in workers:
            rows.append({'local_id': local_id, 'day': day, 'worker_id': worker_id, 'minutes': total})
        day += datetime.timedelta(days=1)
    conn.execute(delete(sum_capacity_day).where(and_(sum_capacity_day.c.local_id == local_id, sum_capacity_day.c.day >= start, sum_capacity_day.c.day <= end)))
    for chunk in _chunks(rows, 1000):
        conn.execute(insert(sum_capacity_day), chunk)
    return len(rows)


def refresh_all_capacity(conn, today: datetime.date):
    for (local_id,) in db.session.query(LocalModel.id).all():
        first_fact = conn.execute(select(func.min(fact_booking.c.day)).where(fact_booking.c.local_id == local_id)).scalar()
        first_cap = conn.execute(select(func.min(sum_capacity_day.c.day)).where(sum_capacity_day.c.local_id == local_id)).scalar()
        start = today - datetime.timedelta(days=CAPACITY_BEHIND_DAYS)
        if first_fact is not None and (first_cap is None or first_fact < first_cap):
            start = min(start, first_fact)  # primera vez (o histórico nuevo): se rellena desde la primera reserva
        refresh_capacity(conn, local_id, start, today + datetime.timedelta(days=CAPACITY_AHEAD_DAYS))


# --------------------------------------------------------------------------------------------------------------------
# Congelado de meses y años cerrados
# --------------------------------------------------------------------------------------------------------------------

def freeze_closed_periods(conn, today: datetime.date, dry_run=False) -> int:
    """Congela clientes distintos, nuevos y recurrentes de cada mes y año ya cerrado (terminó hace más de `FREEZE_GRACE_DAYS`).
    Una vez congelado no se vuelve a tocar: borrar clientes después no cambia el histórico."""
    limit = today - datetime.timedelta(days=FREEZE_GRACE_DAYS)
    frozen = 0
    now = datetime.datetime.utcnow()
    for (local_id,) in conn.execute(select(fact_booking.c.local_id).distinct()).all():
        first = conn.execute(select(func.min(fact_booking.c.day)).where(fact_booking.c.local_id == local_id)).scalar()
        if first is None:
            continue
        done = {(p, s) for p, s in conn.execute(select(sum_period_clients.c.period, sum_period_clients.c.period_start)
                                                .where(sum_period_clients.c.local_id == local_id))}
        month = _month_start(first)
        while _next_month(month) <= limit + datetime.timedelta(days=1):  # el mes terminó (su último día < limit)
            if ('M', month) not in done:
                frozen += _freeze(conn, local_id, 'M', month, _next_month(month), now, dry_run)
            month = _next_month(month)
        year = first.year
        while datetime.date(year + 1, 1, 1) <= limit + datetime.timedelta(days=1):
            if ('Y', datetime.date(year, 1, 1)) not in done:
                frozen += _freeze(conn, local_id, 'Y', datetime.date(year, 1, 1), datetime.date(year + 1, 1, 1), now, dry_run)
            year += 1
    return frozen


def _freeze(conn, local_id, period, start, end, now, dry_run) -> int:
    per_client = conn.execute(select(fact_booking.c.client_ref, func.count())
                              .where(and_(fact_booking.c.local_id == local_id, fact_booking.c.day >= start, fact_booking.c.day < end,
                                          fact_booking.c.status.notin_(NOT_ACTIVE), fact_booking.c.client_ref.is_not(None)))
                              .group_by(fact_booking.c.client_ref)).all()
    new = 0
    refs = [ref for ref, _ in per_client]
    for chunk in _chunks(refs):
        new += conn.execute(select(func.count()).select_from(dim_client).where(and_(
            dim_client.c.local_id == local_id, dim_client.c.client_ref.in_(chunk),
            dim_client.c.first_booking_day >= start, dim_client.c.first_booking_day < end))).scalar() or 0
    if not dry_run:
        upsert(conn, sum_period_clients, [{'local_id': local_id, 'period': period, 'period_start': start, 'distinct_clients': len(per_client),
                                           'new_clients': new, 'repeat_clients': sum(1 for _, n in per_client if n > 1), 'frozen_at': now}])
    return 1


# --------------------------------------------------------------------------------------------------------------------
# Reservas borradas a mano en el origen
# --------------------------------------------------------------------------------------------------------------------

RECONCILE_MAX_DAYS = 150  # por debajo del plazo mínimo de conservación de reservas (6 meses, #220): una reserva purgada no se confunde con una borrada a mano


def reconcile_deleted(conn, today: datetime.date, dry_run=False):
    """Marca como canceladas las reservas recientes o futuras cuyo `booking` ya no existe (borrado a mano). Solo dentro de la ventana
    `WAREHOUSE_RECONCILE_DAYS`: las más antiguas desaparecen del origen por la política de retención (#220) y su hecho **debe** quedarse."""
    since = today - datetime.timedelta(days=min(g.WAREHOUSE_RECONCILE_DAYS, RECONCILE_MAX_DAYS))  # nunca llega a lo que la purga ya pudo borrar
    candidates = conn.execute(select(fact_booking.c.booking_id, fact_booking.c.local_id, fact_booking.c.day, fact_booking.c.client_ref)
                              .where(and_(fact_booking.c.day >= since, fact_booking.c.source_deleted.is_(False)))).all()
    missing = []
    for chunk in _chunks([c.booking_id for c in candidates]):
        present = {i for (i,) in db.session.query(BookingModel.id).filter(BookingModel.id.in_(chunk)).all()}
        missing.extend(set(chunk) - present)
    db.session.rollback()
    if not missing or dry_run:
        return len(missing), set(), set()
    by_id = {c.booking_id: c for c in candidates}
    for chunk in _chunks(missing):
        conn.execute(fact_booking.update().where(fact_booking.c.booking_id.in_(chunk)).values(status=CANCELLED, source_deleted=True))
    return len(missing), {(by_id[i].local_id, by_id[i].day) for i in missing}, {(by_id[i].local_id, by_id[i].client_ref) for i in missing if by_id[i].client_ref}


# --------------------------------------------------------------------------------------------------------------------
# Recordatorios
# --------------------------------------------------------------------------------------------------------------------

def _process_reminders(conn, stats: EtlStats, batch: int, overlap: datetime.timedelta, dry_run: bool):
    mark_dt, mark_id = _get_mark(conn, REMINDER_MARK)
    cursor_dt = (mark_dt - overlap) if mark_dt else None
    cursor_id = 0
    top_dt, top_id = mark_dt, mark_id
    affected: Set[Tuple[str, datetime.date]] = set()
    while True:
        q = db.session.query(ReminderModel.id, ReminderModel.booking_id, ReminderModel.appointment_start, ReminderModel.channel, ReminderModel.status,
                             ReminderModel.datetime_updated)
        if cursor_dt is not None:
            q = q.filter(or_(ReminderModel.datetime_updated > cursor_dt, and_(ReminderModel.datetime_updated == cursor_dt, ReminderModel.id > cursor_id)))
        rows = q.order_by(ReminderModel.datetime_updated, ReminderModel.id).limit(batch).all()
        if not rows:
            break
        if dry_run:
            stats.reminders += len(rows)
            cursor_dt, cursor_id = rows[-1].datetime_updated, rows[-1].id
            if len(rows) < batch:
                break
            continue
        local_of = {}
        for chunk in _chunks({r.booking_id for r in rows}):
            for booking_id, local_id in conn.execute(select(fact_booking.c.booking_id, fact_booking.c.local_id).where(fact_booking.c.booking_id.in_(chunk))):
                local_of[booking_id] = local_id
        out = []
        for r in rows:
            local_id = local_of.get(r.booking_id)
            if local_id is None:
                stats.reminders_orphan += 1
                continue
            out.append({'reminder_id': r.id, 'local_id': local_id, 'booking_id': r.booking_id, 'day': r.appointment_start.date(), 'channel': r.channel,
                        'status': r.status, 'source_updated': r.datetime_updated})
            affected.add((local_id, r.appointment_start.date()))
        upsert(conn, fact_reminder, out)
        stats.reminders += len(out)
        cursor_dt, cursor_id = rows[-1].datetime_updated, rows[-1].id
        if top_dt is None or (cursor_dt, cursor_id) > (top_dt, top_id):
            top_dt, top_id = cursor_dt, cursor_id
        if len(rows) < batch:
            break
    if dry_run:
        return
    _rebuild_reminder_days(conn, affected)
    if top_dt is not None:
        _set_mark(conn, REMINDER_MARK, top_dt, top_id)


def _rebuild_reminder_days(conn, days: Set[Tuple[str, datetime.date]]):
    by_local: Dict[str, Set[datetime.date]] = defaultdict(set)
    for local_id, day in days:
        by_local[local_id].add(day)
    for local_id, local_days in by_local.items():
        for chunk in _chunks(sorted(local_days), 200):
            conn.execute(delete(sum_reminder_day).where(and_(sum_reminder_day.c.local_id == local_id, sum_reminder_day.c.day.in_(chunk))))
            rows = conn.execute(select(fact_reminder.c.day, fact_reminder.c.channel, fact_reminder.c.status, func.count())
                                .where(and_(fact_reminder.c.local_id == local_id, fact_reminder.c.day.in_(chunk)))
                                .group_by(fact_reminder.c.day, fact_reminder.c.channel, fact_reminder.c.status)).all()
            if rows:
                conn.execute(insert(sum_reminder_day), [{'local_id': local_id, 'day': d, 'channel': c, 'status': s, 'reminders': n} for d, c, s, n in rows])


# --------------------------------------------------------------------------------------------------------------------
# Ejecución
# --------------------------------------------------------------------------------------------------------------------

def _finish_batch(conn, days, clients, stats):
    stats.days_rebuilt += rebuild_days(conn, days)
    months = {(local_id, _month_start(day)) for local_id, day in days}
    rebuild_clients(conn, clients, months)


def run_etl(engine=None, dry_run: bool = False, now: Optional[datetime.datetime] = None, uuid=None, max_batches: Optional[int] = None) -> EtlStats:
    """Una ejecución del ETL. `engine` es el del almacén (por defecto `warehouse_engine()`); `now` solo para tests."""
    engine = engine or warehouse_engine()
    if engine is None:
        raise RuntimeError('WAREHOUSE_DATABASE_URI is not set')
    started = time.monotonic()
    stats = EtlStats(dry_run=dry_run)
    overlap = datetime.timedelta(minutes=g.WAREHOUSE_OVERLAP_MINUTES)
    batch = max(1, g.WAREHOUSE_BATCH)
    pause = max(0, g.WAREHOUSE_PAUSE_MS) / 1000.0

    with _operational_guard():
        catalog = _Catalog()
        with engine.connect() as probe:
            mark_dt, mark_id = _get_mark(probe, BOOKING_MARK)
            _, backfill_id = _get_mark(probe, BOOKING_BACKFILL_MARK)
        backfilling = mark_dt is None
        stats.backfill = backfilling

        if dry_run:
            stats.bookings = _count_pending(mark_dt, backfill_id if backfilling else 0)
            _process_reminders_dry(engine, stats, batch, overlap)
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            return stats

        if backfilling:
            _run_backfill(engine, catalog, stats, batch, pause, max_batches)
        else:
            _run_incremental(engine, catalog, stats, mark_dt, mark_id, overlap, batch, pause, max_batches)

        with engine.begin() as conn:
            _process_reminders(conn, stats, batch, overlap, False)
        today = (now or local_now()).date()
        with engine.begin() as conn:
            deleted, d_days, d_clients = reconcile_deleted(conn, today)
            if deleted:
                stats.reconciled_deleted = deleted
                _finish_batch(conn, d_days, d_clients, stats)
            if not stats.backfill or _get_mark(conn, BOOKING_MARK)[0] is not None:
                refresh_all_capacity(conn, today)
                stats.periods_frozen = freeze_closed_periods(conn, today)
    stats.duration_ms = int((time.monotonic() - started) * 1000)
    log('Warehouse ETL finished.', uuid=uuid, event='warehouse.done', **{k: v for k, v in stats.summary().items() if k != 'notes'})
    return stats


def _count_pending(mark_dt, after_id) -> int:
    q = db.session.query(func.count(BookingModel.id))
    if mark_dt is not None:
        q = q.filter(BookingModel.datetime_updated >= mark_dt - datetime.timedelta(minutes=g.WAREHOUSE_OVERLAP_MINUTES))
    else:
        q = q.filter(BookingModel.id > after_id)
    return int(q.scalar() or 0)


def _process_reminders_dry(engine, stats, batch, overlap):
    with engine.connect() as conn:
        _process_reminders(conn, stats, batch, overlap, True)


def _run_backfill(engine, catalog, stats, batch, pause, max_batches):
    with engine.connect() as conn:
        _, after_id = _get_mark(conn, BOOKING_BACKFILL_MARK)
        top = _get_mark(conn, 'booking_backfill_top')[0]
    if top is None:
        top = db.session.query(func.max(BookingModel.datetime_updated)).scalar()
        db.session.rollback()
        if top is None:  # base vacía: la marca queda en «ahora» y el incremental toma el relevo
            top = datetime.datetime.utcnow()
        with engine.begin() as conn:
            _set_mark(conn, 'booking_backfill_top', top, 0)
    while True:
        rows = _fetch_bookings_by_id(after_id, batch)
        db.session.rollback()
        if not rows:
            with engine.begin() as conn:
                _set_mark(conn, BOOKING_MARK, top, 0)
                _del_mark(conn, BOOKING_BACKFILL_MARK)
                _del_mark(conn, 'booking_backfill_top')
            return
        with engine.begin() as conn:
            days, clients = _process_bookings(conn, catalog, rows, stats)
            _finish_batch(conn, days, clients, stats)
            after_id = rows[-1].id
            _set_mark(conn, BOOKING_BACKFILL_MARK, None, after_id)
        db.session.rollback()
        stats.batches += 1
        if max_batches is not None and stats.batches >= max_batches:
            stats.notes.append('backfill incompleto: continúa en la siguiente ejecución')
            return
        time.sleep(pause)


def _run_incremental(engine, catalog, stats, mark_dt, mark_id, overlap, batch, pause, max_batches):
    cursor_dt, cursor_id = mark_dt - overlap, 0
    top = (mark_dt, mark_id)
    while True:
        rows = _fetch_bookings_after(cursor_dt, cursor_id, batch)
        if not rows:
            db.session.rollback()
            break
        with engine.begin() as conn:
            days, clients = _process_bookings(conn, catalog, rows, stats)
            _finish_batch(conn, days, clients, stats)
            last = rows[-1]
            cursor_dt, cursor_id = last.datetime_updated, last.id
            if last.datetime_updated is not None and (last.datetime_updated, last.id) > top:
                top = (last.datetime_updated, last.id)
            _set_mark(conn, BOOKING_MARK, top[0], top[1])
        db.session.rollback()
        stats.batches += 1
        if len(rows) < batch or (max_batches is not None and stats.batches >= max_batches):
            break
        time.sleep(pause)


# --------------------------------------------------------------------------------------------------------------------
# Programación (beat)
# --------------------------------------------------------------------------------------------------------------------

ETL_TASK = 'celery_app.tasks.warehouse_etl'


def beat_schedule() -> dict:
    """Entrada de beat del ETL. Apagado (o sin URI del almacén) no se programa nada. Se lee al arrancar el beat: cambiarlo exige reiniciarlo."""
    if not (g.WAREHOUSE_ENABLED and g.WAREHOUSE_DATABASE_URI):
        return {}
    return {'warehouse-etl': {'task': ETL_TASK, 'schedule': float(max(60, g.WAREHOUSE_ETL_INTERVAL_S)), 'options': {'queue': g.WAREHOUSE_QUEUE}}}


# --------------------------------------------------------------------------------------------------------------------
# Para el borrado de reservas (#220)
# --------------------------------------------------------------------------------------------------------------------

def verified_for_deletion(engine, bookings: Iterable[Tuple[int, str, str, datetime.datetime, datetime.datetime, Optional[datetime.datetime]]]) -> Set[int]:
    """Verificación estricta antes de **borrar** una reserva (#220), la única barrera de un borrado irreversible. De
    `(booking_id, local_id, estado, datetime_init, datetime_end, datetime_updated)` devuelve los ids cuyo hecho:
    es del **mismo local** (la clave del hecho es `(local_id, booking_id)`), coincide en estado, inicio y fin, y se copió **desde la última modificación** de la reserva
    (`source_updated == datetime_updated`, lo que escribe el ETL). Cualquier diferencia (un cambio posterior a la copia, un hecho de otro local o de otro entorno)
    deja la reserva sin verificar y se conserva."""
    expected = {i: (local, status, init, end, updated) for i, local, status, init, end, updated in bookings}
    ok: Set[int] = set()
    with engine.connect() as conn:
        for chunk in _chunks(expected):
            for row in conn.execute(select(fact_booking.c.booking_id, fact_booking.c.local_id, fact_booking.c.status, fact_booking.c.datetime_init,
                                           fact_booking.c.datetime_end, fact_booking.c.source_updated)
                                    .where(fact_booking.c.booking_id.in_(chunk))):
                if (row.local_id, row.status, row.datetime_init, row.datetime_end, row.source_updated) == expected[row.booking_id]:
                    ok.add(row.booking_id)
    return ok


def verified_booking_ids(engine, bookings: Iterable[Tuple[int, str, datetime.datetime]]) -> Set[int]:
    """De `(booking_id, estado, datetime_init)` devuelve los ids cuyo hecho ya está en el almacén y coincide en estado y hora de la cita.
    Verificación laxa (para informes); el borrado de #220 usa `verified_for_deletion`."""
    items = list(bookings)
    expected = {i: (status, init) for i, status, init in items}
    ok: Set[int] = set()
    with engine.connect() as conn:
        for chunk in _chunks(expected):
            for row in conn.execute(select(fact_booking.c.booking_id, fact_booking.c.status, fact_booking.c.datetime_init)
                                    .where(fact_booking.c.booking_id.in_(chunk))):
                if (row.status, row.datetime_init) == expected[row.booking_id]:
                    ok.add(row.booking_id)
    return ok
