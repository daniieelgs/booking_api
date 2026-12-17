"""Informe de la telemetría técnica (#225, docs/telemetry.md): las preguntas del issue, contestadas desde las tablas `tel_*`. SOLO LECTURA.

Para desarrolladores y administradores (lo usa `scripts/telemetry_report.py`); nada de esto sale por `/stats`. Las horas de las tablas son UTC: aquí se
pasan a la zona horaria que se pida (`TELEMETRY_TIMEZONE`, por defecto la del salón) para hablar de «el lunes a las 03:00».

- **Percentiles** (`percentile`): salen de sumar los contadores de los tramos fijos de latencia y se interpolan dentro del tramo. Son una aproximación
  (error como mucho el ancho del tramo); lo que supere el último límite (5000 ms) se marca como «mayor que» en lugar de inventar un valor.
- **Ventana de mantenimiento**: la hora de la semana (en hora local) con menos peticiones por ocurrencia, penalizando las horas en que alguna cola
  llegó a tener mensajes y las que tuvieron un `/health` distinto de `ok`.
"""
import datetime
from collections import defaultdict
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from helpers.TelemetrySchema import LATENCY_BUCKETS_MS, LATENCY_COLUMNS, tel_health_hour, tel_http_hour, tel_queue_hour

WEEKDAYS = ('lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo')
MIN_REQUESTS_FOR_RANKING = 20  # una ruta con menos peticiones no entra en «más lenta» ni en la comparación (el percentil no significa nada)


def percentile(counts: List[int], q: float) -> Tuple[Optional[float], bool]:
    """Percentil `q` (0-1) de un histograma de tramos fijos (`counts` en el orden de `LATENCY_COLUMNS`). Devuelve `(ms, mayor_que)`; sin datos, `(None, False)`."""
    total = sum(counts)
    if total <= 0:
        return None, False
    target = q * total
    cumulative = 0
    for i, count in enumerate(counts):
        if count and cumulative + count >= target:
            if i >= len(LATENCY_BUCKETS_MS):
                return float(LATENCY_BUCKETS_MS[-1]), True
            lower = LATENCY_BUCKETS_MS[i - 1] if i else 0
            upper = LATENCY_BUCKETS_MS[i]
            return round(lower + (upper - lower) * (target - cumulative) / count, 1), False
        cumulative += count
    return float(LATENCY_BUCKETS_MS[-1]), True


def _hist(row) -> List[int]:
    return [int(row[name] or 0) for name in LATENCY_COLUMNS]


def _sums():
    """Columnas sumadas comunes a todas las agrupaciones de `tel_http_hour`."""
    t = tel_http_hour.c
    return [func.sum(t.requests).label('requests'), func.sum(t.status_4xx).label('status_4xx'), func.sum(t.status_5xx).label('status_5xx'),
            func.sum(t.duration_ms_sum).label('duration_ms_sum'), func.sum(t.db_ms_sum).label('db_ms_sum'),
            func.sum(t.db_queries).label('db_queries'), func.sum(t.response_bytes).label('response_bytes'),
            *[func.sum(t[name]).label(name) for name in LATENCY_COLUMNS]]


def _where(since, until, server=None, local=None):
    t = tel_http_hour.c
    conditions = [t.hour >= since, t.hour < until]
    if server:
        conditions.append(t.server == server)
    if local:
        conditions.append(t.local_id == local)
    return conditions


def _stats(row) -> dict:
    requests = int(row['requests'] or 0)
    p50, _ = percentile(_hist(row), 0.50)
    p95, p95_open = percentile(_hist(row), 0.95)
    p99, p99_open = percentile(_hist(row), 0.99)
    return {'requests': requests, 'errors_4xx': int(row['status_4xx'] or 0), 'errors_5xx': int(row['status_5xx'] or 0),
            'avg_ms': round(float(row['duration_ms_sum'] or 0) / requests, 1) if requests else None,
            'p50_ms': p50, 'p95_ms': p95, 'p99_ms': p99, 'p95_open': p95_open, 'p99_open': p99_open,
            'db_ms_total': round(float(row['db_ms_sum'] or 0), 1), 'db_queries': int(row['db_queries'] or 0),
            'response_bytes': int(row['response_bytes'] or 0), 'duration_ms_total': round(float(row['duration_ms_sum'] or 0), 1)}


# --------------------------------------------------------------------------------------------------------------------
# Las preguntas
# --------------------------------------------------------------------------------------------------------------------

def load_by_local(engine, since, until, server=None) -> List[dict]:
    """¿Qué local consume más recursos? Peticiones, tiempo total de servidor y de BD, consultas y bytes por local, con su cuota del total."""
    t = tel_http_hour.c
    with engine.connect() as conn:
        rows = conn.execute(select(t.local_id, *_sums()).where(*_where(since, until, server)).group_by(t.local_id)).mappings().all()
    result = [{'local_id': r['local_id'], **_stats(r)} for r in rows]
    for key in ('requests', 'duration_ms_total', 'db_ms_total'):
        total = sum(r[key] for r in result) or 1
        for r in result:
            r[f'share_{key}'] = round(100 * r[key] / total, 1)
    return sorted(result, key=lambda r: (-r['duration_ms_total'], r['local_id']))


def _local_hours(engine, since, until, tz: ZoneInfo, server=None, local=None) -> Dict[datetime.datetime, int]:
    """Peticiones por hora, con la hora ya en la zona `tz` (naive en hora local)."""
    t = tel_http_hour.c
    with engine.connect() as conn:
        rows = conn.execute(select(t.hour, func.sum(t.requests)).where(*_where(since, until, server, local)).group_by(t.hour)).all()
    out: Dict[datetime.datetime, int] = defaultdict(int)
    for hour, requests in rows:
        out[hour.replace(tzinfo=datetime.timezone.utc).astimezone(tz).replace(tzinfo=None)] += int(requests or 0)
    return out


def _occurrences(first: datetime.datetime, last: datetime.datetime) -> Dict[Tuple[int, int], int]:
    """Cuántas veces aparece cada (día de la semana, hora) entre dos horas locales (ambas incluidas)."""
    count: Dict[Tuple[int, int], int] = defaultdict(int)
    hour = first
    while hour <= last:
        count[(hour.weekday(), hour.hour)] += 1
        hour += datetime.timedelta(hours=1)
    return count


def activity_by_hour(engine, since, until, tz: ZoneInfo, server=None, local=None) -> dict:
    """¿A qué horas hay más actividad? Peticiones por hora de la semana (media por ocurrencia) y por hora del día, en hora local."""
    hours = _local_hours(engine, since, until, tz, server, local)
    if not hours:
        return {'weekday_hour': None, 'hour_of_day': None, 'peak': None, 'valley': None}
    occurrences = _occurrences(min(hours), max(hours))
    grid = [[0.0] * 24 for _ in range(7)]
    totals: Dict[Tuple[int, int], int] = defaultdict(int)
    for hour, requests in hours.items():
        totals[(hour.weekday(), hour.hour)] += requests
    for (weekday, hour), n in occurrences.items():
        grid[weekday][hour] = round(totals.get((weekday, hour), 0) / n, 1)
    by_hour = [round(sum(grid[d][h] for d in range(7)) / 7, 1) for h in range(24)]
    cells = [(grid[d][h], d, h) for d in range(7) for h in range(24)]
    peak, valley = max(cells), min(cells)
    return {'weekday_hour': grid, 'hour_of_day': by_hour,
            'peak': {'weekday': WEEKDAYS[peak[1]], 'hour': peak[2], 'avg_requests': peak[0]},
            'valley': {'weekday': WEEKDAYS[valley[1]], 'hour': valley[2], 'avg_requests': valley[0]}}


def endpoints(engine, since, until, server=None, local=None) -> List[dict]:
    """Estadísticas por ruta y método (sumadas entre horas, locales y servidores)."""
    t = tel_http_hour.c
    with engine.connect() as conn:
        rows = conn.execute(select(t.route, t.method, *_sums()).where(*_where(since, until, server, local)).group_by(t.route, t.method)).mappings().all()
    return [{'route': r['route'], 'method': r['method'], **_stats(r)} for r in rows]


def busiest_endpoints(engine, since, until, limit=10, **kw) -> List[dict]:
    """¿Qué endpoints se usan más?"""
    return sorted(endpoints(engine, since, until, **kw), key=lambda e: (-e['requests'], e['route']))[:limit]


def slowest_endpoints(engine, since, until, limit=10, **kw) -> List[dict]:
    """¿Cuáles tardan más? Por p95, solo rutas con peticiones suficientes."""
    ranked = [e for e in endpoints(engine, since, until, **kw) if e['requests'] >= MIN_REQUESTS_FOR_RANKING and e['p95_ms'] is not None]
    return sorted(ranked, key=lambda e: (-e['p95_ms'], -e['requests'], e['route']))[:limit]


def _change(current, previous) -> Optional[float]:
    return round(100 * (current - previous) / previous, 1) if current is not None and previous else None


def week_over_week(engine, now: datetime.datetime, server=None, local=None, limit=5) -> dict:
    """¿Se responde hoy más rápido o más lento que hace una semana? Últimos 7 días contra los 7 anteriores (global y las rutas que más cambian)."""
    cut, start = now.replace(minute=0, second=0, microsecond=0), now.replace(minute=0, second=0, microsecond=0) - datetime.timedelta(days=14)
    middle = cut - datetime.timedelta(days=7)
    def total(a, b):
        with engine.connect() as conn:
            row = conn.execute(select(*_sums()).where(*_where(a, b, server, local))).mappings().first()
        return _stats(row)

    current, previous = total(middle, cut), total(start, middle)
    now_routes = {(e['route'], e['method']): e for e in endpoints(engine, middle, cut, server, local)}
    before_routes = {(e['route'], e['method']): e for e in endpoints(engine, start, middle, server, local)}
    changed = []
    for key, a in now_routes.items():
        b = before_routes.get(key)
        if b and a['requests'] >= MIN_REQUESTS_FOR_RANKING and b['requests'] >= MIN_REQUESTS_FOR_RANKING and a['p95_ms'] and b['p95_ms']:
            changed.append({'route': key[0], 'method': key[1], 'p95_now_ms': a['p95_ms'], 'p95_before_ms': b['p95_ms'],
                            'p95_change_pct': _change(a['p95_ms'], b['p95_ms']), 'requests_now': a['requests'], 'requests_before': b['requests']})
    changed.sort(key=lambda c: -abs(c['p95_change_pct'] or 0))
    return {'current': current, 'previous': previous, 'p95_change_pct': _change(current['p95_ms'], previous['p95_ms']),
            'p50_change_pct': _change(current['p50_ms'], previous['p50_ms']), 'avg_change_pct': _change(current['avg_ms'], previous['avg_ms']),
            'routes': changed[:limit]}


def maintenance_windows(engine, since, until, tz: ZoneInfo, server=None, top=3) -> dict:
    """¿Cuándo conviene hacer mantenimiento? Las horas de la semana (hora local) con menos peticiones por ocurrencia, evitando las que tuvieron
    colas con mensajes o un `/health` que no fue `ok`. `queue_data` dice si hubo muestras de colas para decidir (si no, la recomendación solo mira las peticiones)."""
    hours = _local_hours(engine, since, until, tz, server)
    if not hours:
        return {'windows': [], 'queue_data': False, 'weeks_observed': 0}
    first, last = min(hours), max(hours)
    occurrences = _occurrences(first, last)
    totals: Dict[Tuple[int, int], int] = defaultdict(int)
    for hour, requests in hours.items():
        totals[(hour.weekday(), hour.hour)] += requests

    def slot_values(table, value_column, extra=()):
        c = table.c
        conditions = [c.hour >= since, c.hour < until] + ([c.server == server] if server else [])
        with engine.connect() as conn:
            return conn.execute(select(c.hour, *[getattr(c, n) for n in (value_column, *extra)]).where(*conditions)).all()

    queue_max: Dict[Tuple[int, int], int] = defaultdict(int)
    queue_data = False
    for hour, depth_max in slot_values(tel_queue_hour, 'depth_max'):
        queue_data = True
        local = hour.replace(tzinfo=datetime.timezone.utc).astimezone(tz)
        key = (local.weekday(), local.hour)
        queue_max[key] = max(queue_max[key], int(depth_max or 0))
    unhealthy: Dict[Tuple[int, int], int] = defaultdict(int)
    for hour, samples, ok in slot_values(tel_health_hour, 'samples', ('ok',)):
        local = hour.replace(tzinfo=datetime.timezone.utc).astimezone(tz)
        unhealthy[(local.weekday(), local.hour)] += int(samples or 0) - int(ok or 0)
    cells = []
    for (weekday, hour), n in occurrences.items():
        key = (weekday, hour)
        cells.append({'weekday': WEEKDAYS[weekday], 'hour': hour, 'avg_requests': round(totals.get(key, 0) / n, 1), 'occurrences': n,
                      'queue_max': queue_max.get(key, 0) if queue_data else None, 'unhealthy_samples': unhealthy.get(key, 0)})
    cells.sort(key=lambda c: (bool(c['queue_max']), c['unhealthy_samples'] > 0, c['avg_requests'], WEEKDAYS.index(c['weekday']), c['hour']))
    return {'windows': cells[:top], 'queue_data': queue_data, 'weeks_observed': round(((last - first) + datetime.timedelta(hours=1)).total_seconds() / (7 * 86400), 1)}


def report(engine, now: datetime.datetime, days: int = 30, tz_name: str = 'Europe/Madrid', server=None, local=None) -> dict:
    """Todas las respuestas juntas (`now` en UTC naive)."""
    tz = ZoneInfo(tz_name)
    until = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    since = until - datetime.timedelta(days=days)
    return {
        'period': {'since': since.isoformat(), 'until': until.isoformat(), 'days': days, 'timezone': tz_name, 'server': server, 'local': local},
        'load_by_local': load_by_local(engine, since, until, server),
        'activity': activity_by_hour(engine, since, until, tz, server, local),
        'busiest_endpoints': busiest_endpoints(engine, since, until, server=server, local=local),
        'slowest_endpoints': slowest_endpoints(engine, since, until, server=server, local=local),
        'week_over_week': week_over_week(engine, now, server, local),
        'maintenance': maintenance_windows(engine, since, until, tz, server),
    }
