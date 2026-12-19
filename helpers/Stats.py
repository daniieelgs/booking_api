"""Consultas de la API de estadísticas (#246, contrato en docs/stats-api.md).

Solo leen del **almacén** (`booking_dw`), por una conexión propia con `max_statement_time`: nunca recorren `booking`. Las dos únicas lecturas de la
base operacional son el nombre de los «mejores clientes» (el almacén no guarda datos personales y `client` no tiene nombre; se lee de la reserva más
reciente de cada uno, 8 clientes por índice) y la comprobación de que un `worker_id` o `service_id` es del local, que hace el recurso.

Los resúmenes son de **grano día**: se pide un rango de fechas, ambos extremos incluidos, y semana, mes o año se obtienen sumando días. Cuando hay
filtro de peluquero y el resumen no lo trae (horas, estados, servicios con minutos, pares, recordatorios) se calcula sobre `fact_booking`, acotado
por el rango máximo y por el índice `(local_id, day)`. Nada de esto escribe en ninguna base.
"""
import calendar
import datetime
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import and_, func, select

import globals as g
from helpers import WarehouseEtl
from helpers.DatetimeHelper import now as local_now
from helpers.error.StatsError.InvalidStatsRequestException import InvalidStatsRequestException
from helpers.WarehouseSchema import (UNASSIGNED_WORKER, dim_client, dim_service, dim_worker, etl_state, fact_booking, fact_booking_service,
                                     fact_reminder, sum_capacity_day, sum_consent_day, sum_day, sum_hour, sum_origin_day, sum_period_clients, sum_reminder_day,
                                     sum_service_day, sum_service_pair_day, sum_status_day, sum_worker_service_day)

WEEKDAYS = ('MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU')
SECTIONS = ('kpis', 'series', 'statuses', 'weekdays', 'hours', 'services', 'workers', 'top_clients', 'service_pairs', 'reminders', 'origins')
DEFAULT_SECTIONS = SECTIONS[:8]  # la pantalla actual; `service_pairs`, `reminders` y `origins` se piden aparte
STATUSES = ('C', 'P', 'D', 'X', 'N')
CANCELLED = 'X'
ABSENT = 'N'  # «Ausente» (#249): ni activa ni ingreso; cuenta aparte (`no_shows`, `lost_revenue`)
NOT_ACTIVE = (CANCELLED, ABSENT)
BUCKETS = ('day', 'month')
COMPARE = ('none', 'previous')
TOP_CLIENTS = 8
TOP_PAIRS = 10
FUTURE_DAYS = 60  # fin por defecto: hoy + estos días (la vista «Total» de la gestión)
MIN_DAY, MAX_DAY = datetime.date(2000, 1, 1), datetime.date(2100, 12, 31)
ANONYMOUS_CLIENT = 'Cliente anonimizado'
IN_CHUNK = 400


# --------------------------------------------------------------------------------------------------------------------
# Fechas y rangos
# --------------------------------------------------------------------------------------------------------------------

def today_of(location: str) -> datetime.date:
    """«Hoy» en la zona del local (los resúmenes están por día de reloj de esa zona)."""
    return local_now(location).date()


def parse_day(value, field: str) -> Optional[datetime.date]:
    """`YYYY-MM-DD` o `YYYY-MM-DD HH:MM:SS` (como `/booking/all`); los resúmenes son por día, así que solo cuenta la fecha."""
    if value is None or value == '':
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            day = datetime.datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            continue
        if not MIN_DAY <= day <= MAX_DAY:  # evita los desbordes de fecha (año 1, año 9999) al calcular el periodo anterior o los tramos
            raise InvalidStatsRequestException(f"'{field}' must be between {MIN_DAY.isoformat()} and {MAX_DAY.isoformat()}.")
        return day
    raise InvalidStatsRequestException(f"'{field}' must be YYYY-MM-DD or YYYY-MM-DD HH:MM:SS.")


def _month_start(day: datetime.date) -> datetime.date:
    return day.replace(day=1)


def _month_end(day: datetime.date) -> datetime.date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _months_inclusive(init: datetime.date, end: datetime.date) -> int:
    return (end.year - init.year) * 12 + end.month - init.month + 1


def _iter_months(init: datetime.date, end: datetime.date):
    month = _month_start(init)
    while month <= end:
        yield month
        month = _month_start(_month_end(month) + datetime.timedelta(days=1))


@dataclass(frozen=True)
class Range:
    init: datetime.date
    end: datetime.date
    rule: str = ''

    @property
    def days(self) -> int:
        return (self.end - self.init).days + 1

    def as_dict(self) -> dict:
        data = {'datetime_init': self.init.isoformat(), 'datetime_end': self.end.isoformat()}
        if self.rule:
            data['rule'] = self.rule
        return data


def first_day(conn, local_id: str) -> Optional[datetime.date]:
    """Primer día con alguna reserva del local (activa o cancelada)."""
    value = conn.execute(select(func.min(sum_day.c.day)).where(sum_day.c.local_id == local_id)).scalar()
    return _as_date(value)


def _as_date(value) -> Optional[datetime.date]:
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


def resolve_range(conn, local_id: str, datetime_init, datetime_end, bucket: Optional[str], today: datetime.date) -> Tuple[Range, str, bool]:
    """Aplica los valores por defecto y los límites. Devuelve `(rango, bucket, es_total)`; `es_total` = no se indicó `datetime_init`."""
    init, end = parse_day(datetime_init, 'datetime_init'), parse_day(datetime_end, 'datetime_end')
    total_view = init is None
    if init is None:
        init = first_day(conn, local_id) or today
    if end is None:
        end = today + datetime.timedelta(days=FUTURE_DAYS)
    if end < init:
        raise InvalidStatsRequestException("'datetime_end' must not be before 'datetime_init'.")
    rng = Range(init, end)
    if bucket is None:
        bucket = 'day' if rng.days <= 62 else 'month'
    check_range_limits(rng, bucket)
    return rng, bucket, total_view


def check_range_limits(rng: Range, bucket: str):
    if bucket == 'day' and rng.days > g.STATS_MAX_DAYS:
        raise InvalidStatsRequestException(f"The range is too long for bucket=day (maximum {g.STATS_MAX_DAYS} days); use bucket=month.")
    if bucket == 'month' and _months_inclusive(rng.init, rng.end) > g.STATS_MAX_MONTHS:
        raise InvalidStatsRequestException(f"The range is too long (maximum {g.STATS_MAX_MONTHS} months).")


def previous_range(rng: Range) -> Range:
    """Periodo anterior: mes natural entero -> mes anterior; año natural entero -> año anterior; si no, el rango inmediatamente anterior de igual duración."""
    if rng.init.day == 1 and rng.end == _month_end(rng.init):
        prev_end = rng.init - datetime.timedelta(days=1)
        return Range(_month_start(prev_end), prev_end, 'previous_month')
    if rng.init == datetime.date(rng.init.year, 1, 1) and rng.end == datetime.date(rng.init.year, 12, 31):
        return Range(datetime.date(rng.init.year - 1, 1, 1), datetime.date(rng.init.year - 1, 12, 31), 'previous_year')
    prev_end = rng.init - datetime.timedelta(days=1)
    return Range(prev_end - datetime.timedelta(days=rng.days - 1), prev_end, 'previous_period')


def parse_sections(include: Optional[str]) -> List[str]:
    if include is None or not include.strip():
        return list(DEFAULT_SECTIONS)
    wanted = [s.strip() for s in include.split(',') if s.strip()]
    unknown = [s for s in wanted if s not in SECTIONS]
    if unknown or not wanted:
        raise InvalidStatsRequestException(f"Unknown section(s) in 'include': {', '.join(unknown) or '(empty)'}. Valid: {', '.join(SECTIONS)}.")
    return [s for s in SECTIONS if s in wanted]  # orden estable, sin duplicados


# --------------------------------------------------------------------------------------------------------------------
# Versión del almacén
# --------------------------------------------------------------------------------------------------------------------

def warehouse_version(conn) -> Optional[str]:
    """Última vez que el ETL escribió una marca: sirve de versión para la caché y de «sincronizado hasta»."""
    value = conn.execute(select(func.max(etl_state.c.datetime_updated))).scalar()
    if value is None:
        return None
    return value.replace(microsecond=0).isoformat() if isinstance(value, datetime.datetime) else str(value)[:19].replace(' ', 'T')


def _f(value) -> float:
    return float(value or 0)


def _chunks(values: List, size: int = IN_CHUNK):
    for i in range(0, len(values), size):
        yield values[i:i + size]


def _ratio(numerator, denominator, digits=4) -> Optional[float]:
    return round(numerator / denominator, digits) if denominator else None


# --------------------------------------------------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------------------------------------------------

class Dashboard:
    """Las secciones del cuadro de mando de un local sobre un rango. Cada sección hace sus consultas una sola vez."""

    def __init__(self, conn, local_id: str, rng: Range, bucket: str, worker_id: Optional[int], today: datetime.date):
        self.conn, self.local_id, self.rng, self.bucket, self.worker_id, self.today = conn, local_id, rng, bucket, worker_id, today

    # ---- filtros comunes ----------------------------------------------------------------------------------------------------------

    def _where(self, table, with_worker=True, day_column='day'):
        conditions = [table.c.local_id == self.local_id, table.c[day_column] >= self.rng.init, table.c[day_column] <= self.rng.end]
        if with_worker and self.worker_id is not None and 'worker_id' in table.c:
            conditions.append(table.c.worker_id == self.worker_id)
        return and_(*conditions)

    def _fact_where(self, active_only=True):
        conditions = [fact_booking.c.local_id == self.local_id, fact_booking.c.day >= self.rng.init, fact_booking.c.day <= self.rng.end]
        if self.worker_id is not None:  # `worker_id = 0` es «sin asignar» y en `fact_booking` es NULL
            conditions.append(fact_booking.c.worker_id.is_(None) if self.worker_id == UNASSIGNED_WORKER else fact_booking.c.worker_id == self.worker_id)
        if active_only:
            conditions.append(fact_booking.c.status.notin_(NOT_ACTIVE))
        return and_(*conditions)

    # ---- nombres (diminutos: decenas de filas por local) -----------------------------------------------------------------------------

    @cached_property
    def service_names(self) -> Dict[int, str]:
        return {r.service_id: r.name for r in self.conn.execute(select(dim_service.c.service_id, dim_service.c.name)
                                                                .where(dim_service.c.local_id == self.local_id))}

    @cached_property
    def worker_names(self) -> Dict[int, Tuple[str, Optional[str]]]:
        return {r.worker_id: (r.name, r.last_name) for r in self.conn.execute(select(dim_worker.c.worker_id, dim_worker.c.name, dim_worker.c.last_name)
                                                                              .where(dim_worker.c.local_id == self.local_id))}

    # ---- filas por día (de aquí salen kpis, series y días de la semana) ---------------------------------------------------------------------

    @cached_property
    def day_rows(self) -> List[Tuple[datetime.date, int, int, float, int]]:
        rows = self.conn.execute(select(sum_day.c.day, func.sum(sum_day.c.active), func.sum(sum_day.c.cancelled), func.sum(sum_day.c.revenue),
                                        func.sum(sum_day.c.minutes))
                                 .where(self._where(sum_day)).group_by(sum_day.c.day).order_by(sum_day.c.day)).all()
        return [(_as_date(r[0]), int(r[1] or 0), int(r[2] or 0), _f(r[3]), int(r[4] or 0)) for r in rows]

    def _capacity(self) -> Tuple[int, int]:
        total = self.conn.execute(select(func.sum(sum_capacity_day.c.minutes)).where(self._where(sum_capacity_day))).scalar()
        until_today = self.conn.execute(select(func.sum(sum_capacity_day.c.minutes))
                                        .where(and_(self._where(sum_capacity_day), sum_capacity_day.c.day <= self.today))).scalar()
        return int(total or 0), int(until_today or 0)

    def _aligned_period(self) -> Optional[Tuple[str, datetime.date]]:
        if self.rng.init.day == 1 and self.rng.end == _month_end(self.rng.init):
            return 'M', self.rng.init
        if self.rng.init == datetime.date(self.rng.init.year, 1, 1) and self.rng.end == datetime.date(self.rng.init.year, 12, 31):
            return 'Y', self.rng.init
        return None

    def _clients(self) -> Tuple[int, int, int]:
        """Clientes distintos, nuevos y recurrentes. Un mes o año natural ya cerrado sale de los valores congelados; lo demás, de `fact_booking`."""
        period = self._aligned_period() if self.worker_id is None else None
        if period:
            row = self.conn.execute(select(sum_period_clients.c.distinct_clients, sum_period_clients.c.new_clients, sum_period_clients.c.repeat_clients)
                                    .where(and_(sum_period_clients.c.local_id == self.local_id, sum_period_clients.c.period == period[0],
                                                sum_period_clients.c.period_start == period[1]))).first()
            if row:
                return int(row[0]), int(row[1]), int(row[2])
        per_client = self.conn.execute(select(fact_booking.c.client_ref, func.count())
                                       .where(and_(self._fact_where(), fact_booking.c.client_ref.is_not(None)))
                                       .group_by(fact_booking.c.client_ref)).all()
        refs = [r[0] for r in per_client]
        new = 0
        for chunk in _chunks(refs):
            new += self.conn.execute(select(func.count()).select_from(dim_client).where(and_(
                dim_client.c.local_id == self.local_id, dim_client.c.client_ref.in_(chunk),
                dim_client.c.first_booking_day >= self.rng.init, dim_client.c.first_booking_day <= self.rng.end))).scalar() or 0
        return len(refs), new, sum(1 for _, n in per_client if n > 1)

    def _lead_days(self) -> Optional[float]:
        value = self.conn.execute(select(func.avg(fact_booking.c.lead_minutes))
                                  .where(and_(self._fact_where(), fact_booking.c.lead_minutes.is_not(None)))).scalar()
        return round(float(value) / 1440, 1) if value is not None else None

    def _absences(self) -> Tuple[int, float]:
        """Ausencias del rango y su ingreso perdido (precio de sus servicios). Son pocas filas: se leen de `fact_booking` por el índice `(local_id, day)`."""
        conditions = [self._fact_where(active_only=False), fact_booking.c.status == ABSENT]
        count, lost = self.conn.execute(select(func.count(), func.coalesce(func.sum(fact_booking.c.price), 0)).where(and_(*conditions))).one()
        return int(count or 0), round(float(lost or 0), 2)

    def kpis(self) -> dict:
        rows = self.day_rows
        active = sum(r[1] for r in rows)
        cancelled = sum(r[2] for r in rows)
        revenue = sum(r[3] for r in rows)
        minutes = sum(r[4] for r in rows)
        minutes_to_date = sum(r[4] for r in rows if r[0] <= self.today)
        worked = [r for r in rows if r[1] > 0]
        best = None
        for r in worked:
            if best is None or r[1] > best[1]:
                best = r
        capacity, capacity_to_date = self._capacity()
        clients, new_clients, repeat_clients = self._clients()
        first = first_day(self.conn, self.local_id)
        no_shows, lost_revenue = self._absences()
        return {
            'total': active + cancelled + no_shows, 'active': active, 'cancelled': cancelled,
            'no_shows': no_shows, 'no_show_rate': _ratio(no_shows, active + no_shows), 'lost_revenue': lost_revenue,
            'revenue': round(revenue, 2), 'avg_ticket': round(revenue / active, 2) if active else 0.0,
            'booked_minutes': minutes, 'booked_minutes_to_date': minutes_to_date,
            'capacity_minutes': capacity, 'occupancy': _ratio(minutes, capacity), 'occupancy_to_date': _ratio(minutes_to_date, capacity_to_date),
            'clients': clients, 'new_clients': new_clients, 'repeat_clients': repeat_clients,
            'lead_days_avg': self._lead_days(), 'avg_duration_minutes': round(minutes / active, 1) if active else None,
            'days_with_bookings': len(worked), 'bookings_per_worked_day': round(active / len(worked), 1) if worked else None,
            'best_day': {'date': best[0].isoformat(), 'count': best[1]} if best else None,
            'first_booking': first.isoformat() if first else None,
        }

    def series(self) -> List[dict]:
        if self.bucket == 'day':
            keys = [(self.rng.init + datetime.timedelta(days=i)).isoformat() for i in range(self.rng.days)]
        else:
            keys = [m.strftime('%Y-%m') for m in _iter_months(self.rng.init, self.rng.end)]
        out = {k: {'key': k, 'count': 0, 'cancelled': 0, 'revenue': 0.0, 'booked_minutes': 0} for k in keys}
        for day, active, cancelled, revenue, minutes in self.day_rows:
            point = out[day.isoformat() if self.bucket == 'day' else day.strftime('%Y-%m')]
            point['count'] += active
            point['cancelled'] += cancelled
            point['revenue'] += revenue
            point['booked_minutes'] += minutes
        for point in out.values():
            point['revenue'] = round(point['revenue'], 2)
        return list(out.values())

    def statuses(self) -> dict:
        out = {s: 0 for s in STATUSES}
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_status_day.c.status, func.sum(sum_status_day.c.bookings))
                                     .where(self._where(sum_status_day)).group_by(sum_status_day.c.status)).all()
        else:
            rows = self.conn.execute(select(fact_booking.c.status, func.count()).where(self._fact_where(active_only=False))
                                     .group_by(fact_booking.c.status)).all()
        for status, n in rows:
            out[status] = out.get(status, 0) + int(n or 0)
        return out

    def weekdays(self) -> List[dict]:
        out = [{'weekday': code, 'count': 0, 'revenue': 0.0} for code in WEEKDAYS]
        for day, active, _cancelled, revenue, _minutes in self.day_rows:
            out[day.weekday()]['count'] += active
            out[day.weekday()]['revenue'] += revenue
        for item in out:
            item['revenue'] = round(item['revenue'], 2)
        return out

    def hours(self) -> List[dict]:
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_hour.c.hour, func.sum(sum_hour.c.bookings), func.sum(sum_hour.c.minutes))
                                     .where(self._where(sum_hour)).group_by(sum_hour.c.hour).order_by(sum_hour.c.hour)).all()
        else:
            rows = self.conn.execute(select(fact_booking.c.hour, func.count(), func.sum(fact_booking.c.duration_min))
                                     .where(self._fact_where()).group_by(fact_booking.c.hour).order_by(fact_booking.c.hour)).all()
        return [{'hour': int(h), 'count': int(n or 0), 'booked_minutes': int(m or 0)} for h, n, m in rows if n]

    def services(self) -> List[dict]:
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_service_day.c.service_id, func.sum(sum_service_day.c.bookings), func.sum(sum_service_day.c.revenue),
                                            func.sum(sum_service_day.c.minutes))
                                     .where(self._where(sum_service_day)).group_by(sum_service_day.c.service_id)).all()
        else:
            rows = self.conn.execute(select(fact_booking_service.c.service_id, func.count(), func.sum(fact_booking_service.c.price),
                                            func.sum(fact_booking_service.c.minutes))
                                     .select_from(fact_booking_service.join(fact_booking, and_(fact_booking.c.local_id == fact_booking_service.c.local_id,
                                                                                                fact_booking.c.booking_id == fact_booking_service.c.booking_id)))
                                     .where(self._fact_where()).group_by(fact_booking_service.c.service_id)).all()
        by_name: Dict[str, dict] = {}
        for service_id, count, revenue, minutes in rows:
            name = self.service_names.get(service_id) or f'#{service_id}'  # el mismo servicio existe una vez por grupo de trabajo: se junta por nombre
            item = by_name.setdefault(name, {'name': name, 'count': 0, 'revenue': 0.0, 'booked_minutes': 0})
            item['count'] += int(count or 0)
            item['revenue'] += _f(revenue)
            item['booked_minutes'] += int(minutes or 0)
        for item in by_name.values():
            item['revenue_per_hour'] = round(item['revenue'] / (item['booked_minutes'] / 60), 2) if item['booked_minutes'] else None
            item['revenue'] = round(item['revenue'], 2)
        return sorted(by_name.values(), key=lambda i: (-i['count'], -i['revenue'], i['name']))

    def workers(self) -> List[dict]:
        rows = self.conn.execute(select(sum_day.c.worker_id, func.sum(sum_day.c.active), func.sum(sum_day.c.revenue), func.sum(sum_day.c.minutes))
                                 .where(self._where(sum_day)).group_by(sum_day.c.worker_id)).all()
        capacity = {r[0]: int(r[1] or 0) for r in self.conn.execute(select(sum_capacity_day.c.worker_id, func.sum(sum_capacity_day.c.minutes))
                                                                    .where(self._where(sum_capacity_day)).group_by(sum_capacity_day.c.worker_id))}
        out = []
        for worker_id, count, revenue, minutes in rows:
            count, minutes = int(count or 0), int(minutes or 0)
            if not count:
                continue
            name, last_name = self.worker_names.get(worker_id, (None, None)) if worker_id != UNASSIGNED_WORKER else (None, None)
            out.append({'id': int(worker_id), 'name': name, 'last_name': last_name, 'count': count, 'revenue': round(_f(revenue), 2),
                        'booked_minutes': minutes, 'occupancy': _ratio(minutes, capacity.get(worker_id, 0))})
        return sorted(out, key=lambda i: (-i['count'], -i['revenue'], i['id']))

    def top_clients(self) -> List[dict]:
        rows = self.conn.execute(select(fact_booking.c.client_ref, func.count().label('n'), func.sum(fact_booking.c.price).label('revenue'),
                                        func.max(fact_booking.c.day))
                                 .where(and_(self._fact_where(), fact_booking.c.client_ref.is_not(None)))
                                 .group_by(fact_booking.c.client_ref)
                                 .order_by(func.count().desc(), func.sum(fact_booking.c.price).desc(), fact_booking.c.client_ref)
                                 .limit(TOP_CLIENTS)).all()
        names = client_names(self.local_id, [r[0] for r in rows])
        return [{'name': names.get(ref) or ANONYMOUS_CLIENT, 'count': int(n), 'revenue': round(_f(revenue), 2), 'last_day': _as_date(last).isoformat()}
                for ref, n, revenue, last in rows]

    def service_pairs(self) -> List[dict]:
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_service_pair_day.c.service_a, sum_service_pair_day.c.service_b, func.sum(sum_service_pair_day.c.bookings))
                                     .where(self._where(sum_service_pair_day)).group_by(sum_service_pair_day.c.service_a, sum_service_pair_day.c.service_b)
                                     .order_by(func.sum(sum_service_pair_day.c.bookings).desc(), sum_service_pair_day.c.service_a,
                                               sum_service_pair_day.c.service_b).limit(TOP_PAIRS)).all()
        else:
            a, b = fact_booking_service.alias('a'), fact_booking_service.alias('b')
            rows = self.conn.execute(select(a.c.service_id, b.c.service_id, func.count())
                                     .select_from(a.join(b, and_(a.c.local_id == b.c.local_id, a.c.booking_id == b.c.booking_id, a.c.service_id < b.c.service_id))
                                                  .join(fact_booking, and_(fact_booking.c.local_id == a.c.local_id, fact_booking.c.booking_id == a.c.booking_id)))
                                     .where(self._fact_where()).group_by(a.c.service_id, b.c.service_id)
                                     .order_by(func.count().desc(), a.c.service_id, b.c.service_id).limit(TOP_PAIRS)).all()
        return [{'a': self.service_names.get(sa) or f'#{sa}', 'b': self.service_names.get(sb) or f'#{sb}', 'count': int(n or 0)} for sa, sb, n in rows]

    def reminders(self) -> dict:
        by_channel: Dict[str, Dict[str, int]] = defaultdict(dict)
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_reminder_day.c.channel, sum_reminder_day.c.status, func.sum(sum_reminder_day.c.reminders))
                                     .where(self._where(sum_reminder_day)).group_by(sum_reminder_day.c.channel, sum_reminder_day.c.status)).all()
            consent_rows = self.conn.execute(select(sum_consent_day.c.consent, func.sum(sum_consent_day.c.bookings))
                                             .where(self._where(sum_consent_day)).group_by(sum_consent_day.c.consent)).all()
        else:
            rows = self.conn.execute(select(fact_reminder.c.channel, fact_reminder.c.status, func.count())
                                     .select_from(fact_reminder.join(fact_booking, and_(fact_booking.c.local_id == fact_reminder.c.local_id,
                                                                                         fact_booking.c.booking_id == fact_reminder.c.booking_id)))
                                     .where(self._fact_where(active_only=False)).group_by(fact_reminder.c.channel, fact_reminder.c.status)).all()
            consent_rows = self.conn.execute(select(fact_booking.c.reminder_consent, func.count()).where(self._fact_where())
                                             .group_by(fact_booking.c.reminder_consent)).all()
        for channel, status, n in rows:
            by_channel[channel][status] = by_channel[channel].get(status, 0) + int(n or 0)
        consent = {'accepted': 0, 'rejected': 0, 'unknown': 0}
        for letter, n in consent_rows:
            consent[{'A': 'accepted', 'D': 'rejected'}.get(letter, 'unknown')] += int(n or 0)
        return {'by_channel': [{'channel': c, 'total': sum(s.values()), 'statuses': dict(sorted(s.items()))} for c, s in sorted(by_channel.items())],
                'consent': consent, 'no_show_by_consent': self._no_show_by_consent()}

    def origins(self) -> List[dict]:
        """Reservas activas e ingresos por quién las creó (#248): `W` web, `S` peluquero, `O` dueña, `A` administrador. Solo los orígenes que aparecen."""
        if self.worker_id is None:
            rows = self.conn.execute(select(sum_origin_day.c.origin, func.sum(sum_origin_day.c.bookings), func.sum(sum_origin_day.c.revenue))
                                     .where(self._where(sum_origin_day)).group_by(sum_origin_day.c.origin)).all()
        else:
            rows = self.conn.execute(select(fact_booking.c.origin, func.count(), func.sum(fact_booking.c.price)).where(self._fact_where())
                                     .group_by(fact_booking.c.origin)).all()
        out = [{'origin': origin, 'count': int(n or 0), 'revenue': round(_f(revenue), 2)} for origin, n, revenue in rows if n]
        return sorted(out, key=lambda i: (-i['count'], i['origin']))

    def _no_show_by_consent(self) -> dict:
        """Tasa de ausencias según la casilla de recordatorios (#249): de las citas ya pasadas confirmadas, hechas o ausentes, cuántas fueron ausencias."""
        rows = self.conn.execute(select(fact_booking.c.reminder_consent, fact_booking.c.status, func.count())
                                 .where(and_(self._fact_where(active_only=False), fact_booking.c.day <= self.today, fact_booking.c.status.in_(('C', 'D', ABSENT))))
                                 .group_by(fact_booking.c.reminder_consent, fact_booking.c.status)).all()
        out = {name: {'bookings': 0, 'no_shows': 0, 'rate': None} for name in ('accepted', 'rejected', 'unknown')}
        for letter, status, n in rows:
            group = out[{'A': 'accepted', 'D': 'rejected'}.get(letter, 'unknown')]
            group['bookings'] += int(n or 0)
            if status == ABSENT:
                group['no_shows'] += int(n or 0)
        for group in out.values():
            group['rate'] = _ratio(group['no_shows'], group['bookings'])
        return out


def client_names(local_id: str, refs: Iterable[int]) -> Dict[int, str]:
    """Nombre más reciente de cada cliente, de su reserva más reciente. Única lectura de `booking` de la API (8 clientes, por el índice de `client_id`);
    un cliente sin reservas (ya borradas por retención) no sale y queda como «Cliente anonimizado»."""
    refs = list(refs)
    if not refs:
        return {}
    from models.booking import BookingModel
    from models.client import ClientModel
    names: Dict[int, str] = {}
    for client_id, name in (BookingModel.query.with_entities(BookingModel.client_id, BookingModel.client_name)
                            .join(ClientModel, ClientModel.id == BookingModel.client_id)
                            .filter(ClientModel.local_id == local_id, BookingModel.client_id.in_(refs))
                            .order_by(BookingModel.id.asc()).all()):
        if name and name.strip():
            names[client_id] = name.strip()  # la última (id más alto) gana
    return names


def build_dashboard(conn, local_id: str, rng: Range, bucket: str, worker_id: Optional[int], today: datetime.date, sections: List[str],
                    compare: str = 'none', total_view: bool = False) -> dict:
    dash = Dashboard(conn, local_id, rng, bucket, worker_id, today)
    out = {'range': {**rng.as_dict(), 'bucket': bucket, 'worker_id': worker_id}}
    for section in sections:
        out[section] = getattr(dash, section)()
    if compare == 'previous' and not total_view:
        prev = previous_range(rng)
        out['compare'] = {'range': prev.as_dict(), 'kpis': Dashboard(conn, local_id, prev, bucket, worker_id, today).kpis()}
    return out


# --------------------------------------------------------------------------------------------------------------------
# Consulta flexible (lista cerrada)
# --------------------------------------------------------------------------------------------------------------------

TIME_GRAINS = ('day', 'week', 'month', 'year')
DIMENSIONS = TIME_GRAINS + ('weekday', 'hour', 'worker', 'service', 'status')
METRICS = ('bookings', 'cancelled', 'revenue', 'booked_minutes', 'avg_ticket', 'occupancy')
FILTERS = ('worker_id', 'service_id', 'status')
ORDER_DIRECTIONS = ('asc', 'desc')


@dataclass(frozen=True)
class Source:
    name: str
    table: object
    columns: Dict[str, str]          # métrica base -> columna del resumen
    shapes: Tuple[frozenset, ...]    # combinaciones de tipos de agrupación que sirve (`time` = día, semana, mes o año)
    filters: Tuple[str, ...]
    dim_columns: Dict[str, str]      # tipo de agrupación -> columna del resumen

    @property
    def metrics(self) -> Tuple[str, ...]:
        derived = []
        if 'revenue' in self.columns and 'bookings' in self.columns:
            derived.append('avg_ticket')
        if self.name == 'day':
            derived.append('occupancy')
        return tuple(self.columns) + tuple(derived)


def _shapes(*shapes) -> Tuple[frozenset, ...]:
    return tuple(frozenset(s) for s in shapes)


SOURCES = (
    Source('day', sum_day, {'bookings': 'active', 'cancelled': 'cancelled', 'revenue': 'revenue', 'booked_minutes': 'minutes'},
           _shapes((), ('time',), ('weekday',), ('worker',), ('time', 'worker')), ('worker_id',), {'worker': 'worker_id'}),
    Source('service', sum_service_day, {'bookings': 'bookings', 'revenue': 'revenue', 'booked_minutes': 'minutes'},
           _shapes((), ('service',), ('time', 'service')), ('service_id',), {'service': 'service_id'}),
    Source('worker_service', sum_worker_service_day, {'bookings': 'bookings', 'revenue': 'revenue'},
           _shapes((), ('worker', 'service')), ('worker_id', 'service_id'), {'worker': 'worker_id', 'service': 'service_id'}),
    Source('status', sum_status_day, {'bookings': 'bookings'},
           _shapes((), ('status',), ('time', 'status')), ('status',), {'status': 'status'}),
    Source('hour', sum_hour, {'bookings': 'bookings', 'booked_minutes': 'minutes'},
           _shapes(('hour',)), (), {'hour': 'hour'}),
)


def _kind(dim: str) -> str:
    return 'time' if dim in TIME_GRAINS else dim


def describe_combinations() -> List[dict]:
    """Combinaciones válidas de `/stats/query` (las publica `/stats/catalog` y las cita el `422`)."""
    out = []
    for source in SOURCES:
        for shape in source.shapes:
            dims = []
            for kind in sorted(shape):
                dims.append('day|week|month|year' if kind == 'time' else kind)
            out.append({'group_by': dims, 'metrics': list(source.metrics), 'filters': list(source.filters)})
    return out


def _combinations_hint() -> str:
    parts = []
    for combo in describe_combinations():
        parts.append(f"[{', '.join(combo['group_by']) or 'no group_by'}] metrics={'/'.join(combo['metrics'])} filters={'/'.join(combo['filters']) or 'none'}")
    return '; '.join(parts)


def validate_query(body: dict) -> dict:
    """Normaliza y valida el cuerpo de `/stats/query` (más allá de lo que ya comprueba el schema) y elige el resumen que lo sirve."""
    metrics = list(dict.fromkeys(body.get('metrics') or []))
    group_by = list(body.get('group_by') or [])
    filters = dict(body.get('filters') or {})
    if not metrics:
        raise InvalidStatsRequestException("'metrics' must have at least one metric.")
    if len(set(group_by)) != len(group_by) or len(group_by) > 2:
        raise InvalidStatsRequestException("'group_by' accepts at most 2 different dimensions.")
    if sum(1 for d in group_by if d in TIME_GRAINS) > 1:
        raise InvalidStatsRequestException("'group_by' accepts only one of day, week, month and year.")
    kinds = frozenset(_kind(d) for d in group_by)
    given_filters = {k for k, v in filters.items() if v not in (None, [])}
    for source in SOURCES:
        if kinds in source.shapes and given_filters <= set(source.filters) and set(metrics) <= set(source.metrics):
            return {'source': source, 'metrics': metrics, 'group_by': group_by, 'filters': {k: filters[k] for k in given_filters}}
    raise InvalidStatsRequestException(f"That combination of metrics, group_by and filters is not available. Valid ones: {_combinations_hint()}.")


def _group_value(dim: str, day: Optional[datetime.date], row) -> object:
    if dim == 'day':
        return day.isoformat()
    if dim == 'week':
        return (day - datetime.timedelta(days=day.weekday())).isoformat()  # lunes de esa semana
    if dim == 'month':
        return day.strftime('%Y-%m')
    if dim == 'year':
        return str(day.year)
    if dim == 'weekday':
        return WEEKDAYS[day.weekday()]
    return row  # worker, service, hour y status llegan ya como valor


def run_query(conn, local_id: str, body: dict, today: datetime.date, rng: Range) -> dict:
    plan = validate_query(body)
    source: Source = plan['source']
    metrics, group_by, filters = plan['metrics'], plan['group_by'], plan['filters']
    table = source.table
    needs_day = any(d in TIME_GRAINS or d == 'weekday' for d in group_by)
    dim_cols = [d for d in group_by if d in source.dim_columns]
    base = [m for m in source.columns if m in metrics or (m in ('revenue', 'bookings') and 'avg_ticket' in metrics)
            or (m == 'booked_minutes' and 'occupancy' in metrics)]

    def where(tbl):
        conditions = [tbl.c.local_id == local_id, tbl.c.day >= rng.init, tbl.c.day <= rng.end]
        if 'worker_id' in filters and 'worker_id' in tbl.c:
            conditions.append(tbl.c.worker_id == filters['worker_id'])
        if 'service_id' in filters and 'service_id' in tbl.c:
            conditions.append(tbl.c.service_id == filters['service_id'])
        if 'status' in filters and 'status' in tbl.c:
            conditions.append(tbl.c.status.in_(filters['status']))
        return and_(*conditions)

    group_cols = ([table.c.day] if needs_day else []) + [table.c[source.dim_columns[d]] for d in dim_cols]
    sums = [func.sum(table.c[source.columns[m]]) for m in base]
    stmt = select(*group_cols, *sums).where(where(table))
    if group_cols:
        stmt = stmt.group_by(*group_cols)
    rows = conn.execute(stmt).all()

    def key_of(row, offset_day: bool, dims_values: Dict[str, object]) -> tuple:
        day = _as_date(row[0]) if offset_day else None
        return tuple(_group_value(d, day, dims_values.get(d)) for d in group_by)

    grouped: Dict[tuple, Dict[str, float]] = {}
    for row in rows:
        i = 1 if needs_day else 0
        values = {d: row[i + n] for n, d in enumerate(dim_cols)}
        key = key_of(row, needs_day, values)
        acc = grouped.setdefault(key, {m: 0 for m in base})
        for n, m in enumerate(base):
            acc[m] += _f(row[i + len(dim_cols) + n]) if m == 'revenue' else int(row[i + len(dim_cols) + n] or 0)

    capacity: Dict[tuple, int] = {}
    if 'occupancy' in metrics:
        cap_cols = ([sum_capacity_day.c.day] if needs_day else []) + ([sum_capacity_day.c.worker_id] if 'worker' in group_by else [])
        cap_stmt = select(*cap_cols, func.sum(sum_capacity_day.c.minutes)).where(where(sum_capacity_day))
        if cap_cols:
            cap_stmt = cap_stmt.group_by(*cap_cols)
        for row in conn.execute(cap_stmt).all():
            i = 1 if needs_day else 0
            key = key_of(row, needs_day, {'worker': row[i]} if 'worker' in group_by else {})
            capacity[key] = capacity.get(key, 0) + int(row[-1] or 0)

    columns = group_by + metrics
    out_rows = []
    for key, acc in grouped.items():
        values = []
        for m in metrics:
            if m == 'avg_ticket':
                values.append(round(acc['revenue'] / acc['bookings'], 2) if acc['bookings'] else 0.0)
            elif m == 'occupancy':
                values.append(_ratio(acc['booked_minutes'], capacity.get(key, 0)))
            elif m == 'revenue':
                values.append(round(acc[m], 2))
            else:
                values.append(int(acc[m]))
        if any(values):  # un grupo donde todo lo pedido es cero (p. ej. un día con solo una cancelada y `bookings`) no es un grupo con datos
            out_rows.append((key, values))

    def sort_value(dim_index: int, value):
        return WEEKDAYS.index(value) if group_by[dim_index] == 'weekday' else value

    order = body.get('order_by') or {}
    if order.get('metric'):
        if order['metric'] not in metrics:
            raise InvalidStatsRequestException("'order_by.metric' must be one of the requested metrics.")
        idx = metrics.index(order['metric'])
        out_rows.sort(key=lambda r: (r[1][idx] is None, r[1][idx] or 0, tuple(sort_value(i, v) for i, v in enumerate(r[0]))),
                      reverse=order.get('direction', 'asc') == 'desc')
    else:
        out_rows.sort(key=lambda r: tuple(sort_value(i, v) for i, v in enumerate(r[0])), reverse=order.get('direction', 'asc') == 'desc')

    limit = min(int(body.get('limit') or g.STATS_QUERY_DEFAULT_ROWS), g.STATS_QUERY_MAX_ROWS)
    labels: Dict[str, dict] = {}
    shown = out_rows[:limit]
    if 'worker' in group_by:
        names = {r.worker_id: (r.name, r.last_name) for r in conn.execute(select(dim_worker.c.worker_id, dim_worker.c.name, dim_worker.c.last_name)
                                                                          .where(dim_worker.c.local_id == local_id))}
        pos = group_by.index('worker')
        labels['worker'] = {str(r[0][pos]): ' '.join(p for p in names.get(r[0][pos], (None, None)) if p) or ('Sin asignar' if r[0][pos] == UNASSIGNED_WORKER else str(r[0][pos]))
                            for r in shown}
    if 'service' in group_by:
        names = {r.service_id: r.name for r in conn.execute(select(dim_service.c.service_id, dim_service.c.name).where(dim_service.c.local_id == local_id))}
        pos = group_by.index('service')
        labels['service'] = {str(r[0][pos]): names.get(r[0][pos], f'#{r[0][pos]}') for r in shown}

    return {'range': rng.as_dict(), 'columns': columns, 'rows': [list(k) + v for k, v in shown], 'total_rows': len(out_rows),
            'truncated': len(out_rows) > limit, 'labels': labels}


# --------------------------------------------------------------------------------------------------------------------
# Catálogo
# --------------------------------------------------------------------------------------------------------------------

def build_catalog(conn, local_id: str) -> dict:
    first = first_day(conn, local_id)
    return {
        'first_day': first.isoformat() if first else None,
        'warehouse_synced_at': warehouse_version(conn),
        'dashboard': {'sections': list(SECTIONS), 'default_sections': list(DEFAULT_SECTIONS), 'buckets': list(BUCKETS), 'compare': list(COMPARE),
                      'weekdays': list(WEEKDAYS), 'statuses': list(STATUSES)},
        'query': {'metrics': list(METRICS), 'group_by': list(DIMENSIONS), 'filters': list(FILTERS), 'order_directions': list(ORDER_DIRECTIONS),
                  'combinations': describe_combinations(), 'default_rows': g.STATS_QUERY_DEFAULT_ROWS, 'max_rows': g.STATS_QUERY_MAX_ROWS},
        'limits': {'max_days_bucket_day': g.STATS_MAX_DAYS, 'max_months': g.STATS_MAX_MONTHS, 'top_clients': TOP_CLIENTS, 'service_pairs': TOP_PAIRS,
                   'default_end_days_ahead': FUTURE_DAYS},
    }


def engine():
    """Engine del almacén; `None` si no hay URI (lo traduce el recurso a 503). Lo cambian los tests."""
    return WarehouseEtl.warehouse_engine()
