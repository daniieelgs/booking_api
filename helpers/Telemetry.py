"""Telemetría técnica (#225, docs/telemetry.md): agregación horaria de los logs JSON, y muestreo de colas y de `/health`.

Para los desarrolladores y administradores, **no** para los locales: nada de esto sale por `/stats`. Escribe en las tablas `tel_*` del almacén
(`helpers/TelemetrySchema.py`), nunca en la base operacional, y corre en Celery (cola `warehouse`), fuera de la petición.

**Agregación de logs.** Lee `app-*.jsonl`, `celery-*.jsonl` y `reminders-*.jsonl` de `LOG_DIR` (los ficheros por día de `helpers/StructuredLog.py`)
desde el último desplazamiento guardado por fichero (`tel_log_offset`) y suma por hora, servidor y etiquetas:

- *Exactamente una vez*: las sumas y el nuevo desplazamiento se confirman en **la misma transacción**, con la fila del desplazamiento bloqueada
  (`FOR UPDATE`): dos ejecuciones a la vez no suman dos veces ni se pisan. Si falla, no queda nada a medias y la siguiente continúa donde estaba.
- *Reprocesar un tramo no duplica*: `reprocess(...)` borra las horas desde el comienzo de un día y reinicia los desplazamientos de esos días, en una
  sola transacción; la agregación normal las recalcula desde los logs. Se niega si faltan los logs de algún día (borraría datos sin poder recalcularlos).
- Una línea que no es JSON válido, o a medias en la cola del fichero, no rompe nada: las completas se procesan y la incompleta espera a la siguiente pasada.

**Sin datos personales.** Solo se leen campos concretos de tres tipos de evento (`http.request`, `booking.*`, `task.*`); la IP, `uuid`, `msg`,
`error` y el resto de `data` no se tocan. Las etiquetas se **validan**: la ruta es una plantilla de nuestras reglas, el método sale de una lista cerrada y el
`local_id` debe ser de un local que existe (un texto cualquiera de la URL se cuenta como «sin local»): quien mande peticiones con ids inventados no puede
llenar la tabla de etiquetas ni colar texto.
"""
import datetime
import json
import math
import os
import re
import time
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import delete, func, insert, select, update

import globals as g
from helpers.TelemetrySchema import (LATENCY_BUCKETS_MS, LATENCY_COLUMNS, LOG_TABLES, MAX_COLUMNS, NO_LOCAL, tel_booking_hour, tel_health_hour,
                                     tel_http_hour, tel_log_offset, tel_queue_hour, tel_task_hour)

LOG_FILE = re.compile(r'^(app|celery|reminders)-(\d{4})-(\d{2})-(\d{2})\.jsonl$')  # no `error-*`: repite lo de los demás
METHODS = frozenset({'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'})
BOOKING_COLUMNS = {'booking.created': 'created', 'booking.lock_waited': 'lock_waited', 'booking.lock_timeout': 'lock_timeouts',
                   'booking.slot_conflict': 'slot_conflicts'}
HEALTH_STATES = ('ok', 'degraded', 'error', 'critical')
TASK_NAME = re.compile(r'[\w.\-]{1,120}')  # siempre con `fullmatch` (con `$`, un `\n` final también pasaría)
LOCAL_ID = re.compile(r'[A-Za-z0-9]{1,32}')
ROUTE_TEXT = re.compile(r'[\x21-\x7e]{1,500}')  # ASCII imprimible sin espacios: una plantilla de ruta, nunca texto libre
MAX_NUMBER = 1e12  # un valor mayor no es una medida real (y desbordaría BIGINT)
UNMATCHED = 'unmatched'
CHUNK = 400
OFFSET_KEEP_DAYS_AFTER_LOGS = 14  # la fila de un log que ya no existe se borra cuando su fecha (la del nombre) supera la retención de logs más este margen


# --------------------------------------------------------------------------------------------------------------------
# Resultado
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class TelemetryStats:
    files: int = 0
    lines: int = 0          # líneas leídas
    counted: int = 0        # líneas que han sumado en alguna tabla
    skipped: int = 0        # líneas que no eran JSON o no tenían la forma esperada
    bytes_read: int = 0
    pending: bool = False   # quedan datos por leer (se alcanzó el máximo de bytes de la pasada)
    rows: Dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict:
        return {'files': self.files, 'lines': self.lines, 'counted': self.counted, 'skipped': self.skipped, 'bytes_read': self.bytes_read,
                'pending': self.pending, 'rows': dict(self.rows)}


# --------------------------------------------------------------------------------------------------------------------
# Acumulador: líneas de log -> filas por hora
# --------------------------------------------------------------------------------------------------------------------

def _hour_of(ts) -> Optional[datetime.datetime]:
    """Inicio de la hora (UTC) de un `ts` ISO (`2030-06-15T10:00:00.123Z`); `None` si no tiene esa forma."""
    try:
        if not isinstance(ts, str) or len(ts) < 13 or ts[4] != '-' or ts[10] != 'T':
            return None
        return datetime.datetime(int(ts[0:4]), int(ts[5:7]), int(ts[8:10]), int(ts[11:13]))
    except ValueError:
        return None


def _number(value) -> Optional[float]:
    """Un número de medida: finito, no negativo y razonable (`json.loads` admite `Infinity` y enteros enormes)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 <= value <= MAX_NUMBER else None


def latency_column(ms: float) -> str:
    """Tramo de latencia (`lat_le_<ms>`) al que pertenece una duración: el primero cuyo límite no supera."""
    return LATENCY_COLUMNS[bisect_left(LATENCY_BUCKETS_MS, ms)]


def _blank(table, key: dict) -> dict:
    row = dict(key)
    for column in table.columns:
        if column.name not in row:
            row[column.name] = 0
    return row


def normalize_server(value) -> str:
    """Nombre de servidor tal como se guarda (cabe en la columna): se usa igual en las filas, en los desplazamientos y al reprocesar."""
    return (value or 'unknown')[:40]


class Accumulator:
    """Suma líneas de log en filas de `tel_http_hour`, `tel_booking_hour` y `tel_task_hour`."""

    def __init__(self, default_server: str, known_locals: Optional[Set[str]] = None):
        self.default_server = normalize_server(default_server)
        self.known_locals = known_locals  # None = vale cualquier id con forma de id (tests); en producción, los locales que existen
        self.http: Dict[tuple, dict] = {}
        self.booking: Dict[tuple, dict] = {}
        self.task: Dict[tuple, dict] = {}
        self.counted = 0
        self.skipped = 0
        self._hours: Dict[str, Optional[datetime.datetime]] = {}

    # -- etiquetas validadas
    def _hour(self, entry) -> Optional[datetime.datetime]:
        ts = entry.get('ts')
        prefix = ts[:13] if isinstance(ts, str) else None
        if prefix not in self._hours:
            self._hours[prefix] = _hour_of(ts)
        return self._hours[prefix]

    def _server(self, entry) -> str:
        value = entry.get('server_name')
        return value[:40] if isinstance(value, str) and value else self.default_server

    def _local(self, value) -> str:
        text = str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else ''
        if not LOCAL_ID.fullmatch(text):
            return NO_LOCAL
        return text if self.known_locals is None or text in self.known_locals else NO_LOCAL

    # -- eventos
    def add(self, entry) -> None:
        if not isinstance(entry, dict):
            self.skipped += 1
            return
        event = entry.get('event')
        if event == 'http.request':
            ok = self._http(entry)
        elif event in BOOKING_COLUMNS:
            ok = self._booking(event, entry)
        elif event in ('task.finished', 'task.failed', 'task.retry'):
            ok = self._task(event, entry)
        else:
            return  # un evento que no es de telemetría: ni cuenta ni es un error
        if ok:
            self.counted += 1
        else:
            self.skipped += 1

    def _http(self, entry) -> bool:
        hour, status = self._hour(entry), entry.get('status')
        if hour is None or not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
            return False
        route = entry.get('route')
        route = route[:120] if isinstance(route, str) and ROUTE_TEXT.fullmatch(route) and (route.startswith('/') or route == UNMATCHED) else UNMATCHED
        method = entry.get('method')
        method = method if method in METHODS else 'OTHER'
        key = (hour, self._server(entry), self._local(entry.get('local_id')), route, method)
        row = self.http.get(key)
        if row is None:
            row = self.http[key] = _blank(tel_http_hour, dict(zip(('hour', 'server', 'local_id', 'route', 'method'), key)))
        row['requests'] += 1
        row[f'status_{status // 100}xx'] += 1
        duration = _number(entry.get('duration_ms'))
        if duration is not None:
            row['duration_ms_sum'] += duration
            row[latency_column(duration)] += 1
        data = entry.get('data') if isinstance(entry.get('data'), dict) else {}
        row['db_ms_sum'] += _number(data.get('db_ms')) or 0
        row['db_queries'] += int(_number(data.get('db_queries')) or 0)
        row['response_bytes'] += int(_number(data.get('response_bytes')) or 0)
        return True

    def _booking(self, event, entry) -> bool:
        column = BOOKING_COLUMNS[event]
        hour = self._hour(entry)
        if hour is None:
            return False
        key = (hour, self._server(entry), self._local(entry.get('local_id')))
        row = self.booking.get(key)
        if row is None:
            row = self.booking[key] = _blank(tel_booking_hour, dict(zip(('hour', 'server', 'local_id'), key)))
        row[column] += 1
        if column == 'lock_waited':
            data = entry.get('data') if isinstance(entry.get('data'), dict) else {}
            row['lock_wait_ms_sum'] += _number(data.get('waited_ms')) or 0
        return True

    def _task(self, event, entry) -> bool:
        hour = self._hour(entry)
        data = entry.get('data') if isinstance(entry.get('data'), dict) else {}
        name = data.get('task')
        if hour is None or not isinstance(name, str) or not TASK_NAME.fullmatch(name):
            return False
        key = (hour, self._server(entry), name)
        row = self.task.get(key)
        if row is None:
            row = self.task[key] = _blank(tel_task_hour, dict(zip(('hour', 'server', 'task'), key)))
        if event == 'task.finished':
            row['runs'] += 1
            duration = _number(entry.get('duration_ms')) or 0
            row['duration_ms_sum'] += duration
            row['duration_ms_max'] = max(row['duration_ms_max'], duration)
        elif event == 'task.failed':
            row['failures'] += 1
        else:
            row['retries'] += 1
        return True

    def tables(self) -> List[Tuple[object, List[dict]]]:
        return [(tel_http_hour, list(self.http.values())), (tel_booking_hour, list(self.booking.values())),
                (tel_task_hour, list(self.task.values()))]


# --------------------------------------------------------------------------------------------------------------------
# Escritura: sumar (no sobrescribir)
# --------------------------------------------------------------------------------------------------------------------

def upsert_add(conn, table, rows: List[dict]) -> None:
    """INSERT ... ON DUPLICATE KEY UPDATE sumando a lo que ya hay (y quedándose con el máximo en las columnas `MAX_COLUMNS`)."""
    if not rows:
        return
    pk = [c.name for c in table.primary_key.columns]
    values = [c.name for c in table.columns if c.name not in pk]
    maxima = MAX_COLUMNS.get(table.name, ())
    sqlite = conn.dialect.name == 'sqlite'
    for i in range(0, len(rows), CHUNK):
        chunk = rows[i:i + CHUNK]
        if sqlite:
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
            stmt = dialect_insert(table).values(chunk)
            new = stmt.excluded
            stmt = stmt.on_conflict_do_update(index_elements=pk, set_={
                c: (func.max(table.c[c], new[c]) if c in maxima else table.c[c] + new[c]) for c in values})
        else:
            from sqlalchemy.dialects.mysql import insert as dialect_insert
            stmt = dialect_insert(table).values(chunk)
            new = stmt.inserted
            stmt = stmt.on_duplicate_key_update(**{
                c: (func.greatest(table.c[c], new[c]) if c in maxima else table.c[c] + new[c]) for c in values})
        conn.execute(stmt)


# --------------------------------------------------------------------------------------------------------------------
# Lectura incremental de los ficheros de log
# --------------------------------------------------------------------------------------------------------------------

def list_log_files(log_dir: str) -> List[Tuple[datetime.date, str, str]]:
    """`(día, fuente, nombre)` de los ficheros de log de telemetría de `log_dir`, de los más antiguos a los más nuevos."""
    found = []
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    for name in names:
        match = LOG_FILE.match(name)
        if match:
            try:
                found.append((datetime.date(int(match.group(2)), int(match.group(3)), int(match.group(4))), match.group(1), name))
            except ValueError:
                continue
    return sorted(found)


def read_new_lines(path: str, start: int, max_bytes: int, skip_oversize: bool = True) -> Tuple[List[bytes], int]:
    """Líneas completas de `path` desde `start` (hasta `max_bytes`) y el desplazamiento tras la última. Una línea a medias al final se deja
    para la siguiente pasada. Una línea más larga que `max_bytes` se salta (no se queda el lector atascado) **solo con `skip_oversize`**: cuando
    `max_bytes` es lo que sobra del presupuesto de la pasada, una línea que no cabe no es gigante, está cortada, y se deja para la siguiente."""
    with open(path, 'rb') as f:
        f.seek(start)
        chunk = f.read(max_bytes)
    end = chunk.rfind(b'\n')
    if end < 0:
        return [], start + len(chunk) if skip_oversize and len(chunk) >= max_bytes else start
    return chunk[:end + 1].splitlines(), start + end + 1


def parse_lines(lines: Iterable[bytes], accumulator: Accumulator) -> int:
    """Suma las líneas en el acumulador; devuelve cuántas no eran JSON válido."""
    bad = 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw, parse_constant=_reject_constant)
            accumulator.add(entry)
        except (ValueError, RecursionError, OverflowError, TypeError, AttributeError):  # una línea «veneno» se salta: no puede atascar la agregación
            bad += 1
    return bad


def _reject_constant(name):
    raise ValueError(f'constante no válida en JSON: {name}')  # `NaN`, `Infinity`


def _offset_query(server: str, name: str):
    return select(tel_log_offset.c.bytes_read).where(tel_log_offset.c.server == server, tel_log_offset.c.log_file == name)


def _read_offset(conn, server: str, name: str, lock: bool) -> int:
    """Desplazamiento guardado de un fichero. Con `lock`, crea su fila si no existe y la deja bloqueada (`FOR UPDATE`) hasta el final de la transacción."""
    if not lock:
        row = conn.execute(_offset_query(server, name)).first()
        return int(row[0]) if row else 0
    if conn.execute(_offset_query(server, name)).first() is None:
        conn.execute(_insert_ignore(conn, tel_log_offset, {'server': server, 'log_file': name, 'bytes_read': 0,
                                                           'datetime_updated': datetime.datetime.utcnow()}))
    return int(conn.execute(_offset_query(server, name).with_for_update()).first()[0])


def _insert_ignore(conn, table, values: dict):
    if conn.dialect.name == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
        return dialect_insert(table).values(values).on_conflict_do_nothing()
    from sqlalchemy.dialects.mysql import insert as dialect_insert
    return dialect_insert(table).values(values).prefix_with('IGNORE')


def run_aggregation(engine, log_dir: str, server: str, known_locals: Set[str], max_bytes: Optional[int] = None,
                    dry_run: bool = False, uuid=None) -> TelemetryStats:
    """Una pasada: procesa lo nuevo de cada fichero de log (de más antiguo a más nuevo) hasta `max_bytes` en total."""
    total_budget = budget = max_bytes if max_bytes is not None else g.TELEMETRY_MAX_BYTES_PER_RUN
    server = normalize_server(server)
    stats = TelemetryStats()
    started = time.perf_counter()
    listing = list_log_files(log_dir) if os.path.isdir(log_dir) else None
    if listing is None:  # un montaje caído o un directorio equivocado no es «no hay logs»: no se toca nada
        g.log('The log directory does not exist; nothing was aggregated.', level='ERROR', uuid=uuid, event='telemetry.log_dir_missing')
        return stats
    for _day, _source, name in listing:
        if budget <= 0:
            stats.pending = True
            break
        path = os.path.join(log_dir, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        with engine.begin() as conn:
            offset = _read_offset(conn, server, name, lock=not dry_run)
            if size < offset:  # el fichero es más pequeño que lo leído: lo sustituyeron o lo truncaron; se vuelve a empezar
                g.log(f'The log file {name} is smaller than what was read; reading it again from the start.', level='WARNING',
                      uuid=uuid, event='telemetry.log_reset', log_file=name)
                offset = 0
            if size == offset:
                continue
            lines, new_offset = read_new_lines(path, offset, budget, skip_oversize=budget >= total_budget)
            if new_offset == offset:
                if size > offset and budget < total_budget:  # lo que sobra del presupuesto no alcanza para una línea entera: la siguiente pasada
                    stats.pending = True
                    break
                continue
            accumulator = Accumulator(server, known_locals)
            bad = parse_lines(lines, accumulator)
            stats.files += 1
            stats.lines += len(lines)
            stats.counted += accumulator.counted
            stats.skipped += accumulator.skipped + bad
            stats.bytes_read += new_offset - offset
            budget -= new_offset - offset
            if size > new_offset:
                stats.pending = True
            if dry_run:
                continue
            for table, rows in accumulator.tables():
                upsert_add(conn, table, rows)
                stats.rows[table.name] = stats.rows.get(table.name, 0) + len(rows)
            conn.execute(update(tel_log_offset).where(tel_log_offset.c.server == server, tel_log_offset.c.log_file == name)
                         .values(bytes_read=new_offset, datetime_updated=datetime.datetime.utcnow()))
    if not dry_run and listing:
        _prune_offsets(engine, server, {name for _d, _s, name in listing})
    g.log('Telemetry aggregation finished.', uuid=uuid, event='telemetry.aggregated', duration_ms=round((time.perf_counter() - started) * 1000, 1),
          files=stats.files, lines=stats.lines, counted=stats.counted, skipped=stats.skipped, bytes_read=stats.bytes_read, pending=stats.pending,
          dry_run=dry_run)
    return stats


def _prune_offsets(engine, server: str, existing: Set[str]) -> None:
    """Quita los desplazamientos de logs que ya no existen: solo los de ficheros cuya **fecha (la del nombre)** supera la retención de logs más un margen,
    nunca por la hora de la última actualización (un fallo al listar el directorio no puede hacer que se relean y dupliquen meses de datos)."""
    limit = datetime.datetime.utcnow().date() - datetime.timedelta(days=g.PURGE_LOG_DAYS + OFFSET_KEEP_DAYS_AFTER_LOGS)
    with engine.begin() as conn:
        names = [row[0] for row in conn.execute(select(tel_log_offset.c.log_file).where(tel_log_offset.c.server == server)).all()]
        old = []
        for name in names:
            match = LOG_FILE.match(name)
            if name in existing or not match:
                continue
            try:
                if datetime.date(int(match.group(2)), int(match.group(3)), int(match.group(4))) < limit:
                    old.append(name)
            except ValueError:
                continue
        if old:
            conn.execute(delete(tel_log_offset).where(tel_log_offset.c.server == server, tel_log_offset.c.log_file.in_(old)))


class ReprocessError(RuntimeError):
    pass


def reprocess_missing(log_dir: str, since: datetime.date, today: Optional[datetime.date] = None) -> Dict[str, List[str]]:
    """Días (AAAA-MM-DD) desde `since` que no tienen su log, por fuente: `app` (de donde salen las peticiones y las reservas) y `celery` (las tareas).
    Lo que falte son horas que un reprocesado borraría sin poder recalcular. (`reminders` no se exige: solo existe si los recordatorios están activos.)"""
    today = today or datetime.datetime.utcnow().date()
    files = [f for f in list_log_files(log_dir) if f[0] >= since]
    last = max([today] + [day for day, _s, _n in files])  # nunca más corto que el último log que existe (relojes y zonas horarias)
    days = [since + datetime.timedelta(days=i) for i in range((last - since).days + 1)]
    missing = {}
    for source in ('app', 'celery'):
        have = {day for day, s, _n in files if s == source}
        gone = [d.isoformat() for d in days if d not in have]
        if gone:
            missing[source] = gone
    return missing


def reprocess(engine, log_dir: str, server: str, since: datetime.date, today: Optional[datetime.date] = None, force: bool = False) -> dict:
    """Prepara un reprocesado desde el comienzo del día `since`: borra las horas de este servidor desde ese día en las tablas que salen de logs y
    reinicia los desplazamientos de esos ficheros, en **una** transacción. Después, la agregación normal recalcula todo desde los logs.

    Se niega (`ReprocessError`) si algún día entre `since` y hoy no tiene su log de la API o de Celery (`reprocess_missing`): borraría horas que ya no se
    pueden recalcular. Con `force` las borra igualmente. Límite conocido: el fichero es del día UTC en que se **escribe** la línea, y una de las 23:59:59
    puede caer en el del día siguiente; reprocesar desde ese día la contaría otra vez (a lo sumo unas pocas líneas).
    Devuelve `{'deleted': {tabla: filas}, 'files_reset': n}`.
    """
    server = normalize_server(server)
    missing = reprocess_missing(log_dir, since, today)
    if missing and not force:
        detail = '; '.join(f'{source}: {", ".join(days[:5])}' + ('…' if len(days) > 5 else '') for source, days in missing.items())
        raise ReprocessError(f'faltan logs de días que se borrarían y no se pueden recalcular ({detail}). Usa force solo si aceptas perder esas horas')
    files = [f for f in list_log_files(log_dir) if f[0] >= since]
    start = datetime.datetime.combine(since, datetime.time())
    deleted = {}
    with engine.begin() as conn:
        for table in LOG_TABLES:
            result = conn.execute(delete(table).where(table.c.server == server, table.c.hour >= start))
            deleted[table.name] = result.rowcount
        names = [name for _d, _s, name in files]
        if names:
            conn.execute(update(tel_log_offset).where(tel_log_offset.c.server == server, tel_log_offset.c.log_file.in_(names)).values(bytes_read=0))
    return {'deleted': deleted, 'files_reset': len(files)}


# --------------------------------------------------------------------------------------------------------------------
# Muestras: colas y /health
# --------------------------------------------------------------------------------------------------------------------

def _hour_start(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    now = now or datetime.datetime.utcnow()
    return now.replace(minute=0, second=0, microsecond=0)


def configured_queues() -> List[str]:
    return [q.strip() for q in g.TELEMETRY_QUEUES.split(',') if q.strip()][:12]


def read_queue_depths(redis_connection, queues: Iterable[str]) -> Dict[str, int]:
    """Mensajes pendientes en cada cola de Celery (`LLEN` de la lista del broker). Una cola que no existe tiene 0."""
    return {q: int(redis_connection.llen(q) or 0) for q in queues}


def record_queue_depths(engine, server: str, depths: Dict[str, int], now: Optional[datetime.datetime] = None) -> None:
    hour = _hour_start(now)
    rows = [{'hour': hour, 'server': server[:40], 'queue': q[:40], 'samples': 1, 'depth_sum': d, 'depth_max': d} for q, d in depths.items()]
    with engine.begin() as conn:
        upsert_add(conn, tel_queue_hour, rows)


def record_health(engine, server: str, status: str, now: Optional[datetime.datetime] = None) -> None:
    if status not in HEALTH_STATES:
        raise ValueError(f'estado de salud desconocido: {status!r}')
    row = {'hour': _hour_start(now), 'server': server[:40], 'samples': 1, **{s: int(s == status) for s in HEALTH_STATES}}
    with engine.begin() as conn:
        upsert_add(conn, tel_health_hour, [row])


def current_health() -> str:
    """Estado de `/health` ahora mismo, sin escribir su aviso en el log (esta tarea lo mide cada minuto)."""
    from helpers import HealthController as hc
    database = hc.check_database()
    redis = hc.check_redis()
    worker = hc.check_worker() if redis else False
    return hc.compute_status(database, redis, worker)


# --------------------------------------------------------------------------------------------------------------------
# Tareas programadas (las llama `celery_app/tasks.py`) y calendario de beat
# --------------------------------------------------------------------------------------------------------------------

AGGREGATE_TASK = 'celery_app.tasks.telemetry_aggregate'
SAMPLE_TASK = 'celery_app.tasks.telemetry_sample'


def enabled() -> bool:
    return bool(g.TELEMETRY_ENABLED and g.WAREHOUSE_DATABASE_URI)


def beat_schedule() -> dict:
    """Entradas de beat de la telemetría (se unen a las del ETL en `make_celery_warehouse.py`). Apagada, o sin almacén, no se programa nada."""
    if not enabled():
        return {}
    options = {'queue': g.WAREHOUSE_QUEUE}
    return {'telemetry-aggregate': {'task': AGGREGATE_TASK, 'schedule': float(max(60, g.TELEMETRY_INTERVAL_S)), 'options': options},
            'telemetry-sample': {'task': SAMPLE_TASK, 'schedule': float(max(30, g.TELEMETRY_SAMPLE_INTERVAL_S)), 'options': options}}


def operational_local_ids() -> Set[str]:
    """Ids de los locales que existen (para no aceptar como etiqueta un texto cualquiera de una URL)."""
    from db import db
    from models.local import LocalModel
    return {str(row[0]) for row in db.session.execute(select(LocalModel.id)).all()}


def run_scheduled_aggregation(uuid=None, engine=None) -> Optional[dict]:
    """Una pasada de la agregación con la configuración del entorno. `None` si la telemetría está apagada."""
    if not g.TELEMETRY_ENABLED:
        g.log('Telemetry is disabled (TELEMETRY_ENABLED is off).', uuid=uuid, event='telemetry.disabled')
        return None
    from helpers.WarehouseEtl import warehouse_engine
    engine = engine or warehouse_engine()
    if engine is None:
        g.log('Telemetry needs WAREHOUSE_DATABASE_URI.', level='WARNING', uuid=uuid, event='telemetry.disabled')
        return None
    return run_aggregation(engine, g.LOG_DIR, g.SERVER_NAME, known_locals=operational_local_ids(), uuid=uuid).summary()


def run_scheduled_sample(uuid=None, engine=None) -> Optional[dict]:
    """Mide la profundidad de las colas y el estado de `/health` y los suma a su hora. `None` si la telemetría está apagada."""
    if not g.TELEMETRY_ENABLED:
        return None
    from helpers.WarehouseEtl import warehouse_engine
    engine = engine or warehouse_engine()
    if engine is None:
        return None
    server = normalize_server(g.SERVER_NAME)
    result = {}
    try:
        from helpers.Database import create_redis_connection
        connection = create_redis_connection()
        depths = read_queue_depths(connection, configured_queues()) if connection is not None else {}
        if depths:
            record_queue_depths(engine, server, depths)
        result['queues'] = depths
    except Exception as e:  # Redis caído: se anota en la salud (error), no se pierde la otra muestra
        g.log('Telemetry could not read the queue depths.', level='WARNING', uuid=uuid, error=e, event='telemetry.sample_failed', what='queues')
    status = current_health()
    record_health(engine, server, status)
    result['health'] = status
    return result
