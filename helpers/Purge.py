"""Purga de datos caducados (#215, #220): ficheros de log, informes del frontend, tokens de sesión, recordatorios terminales, reservas antiguas, telemetría técnica y claves de Redis.

Pensada para no estorbar a las reservas (la BD es compartida por los dos servidores):

- **Idempotente**: borra por identificador; ejecutarla dos veces, o a la vez desde los dos servidores, no daña nada.
- **Por lotes**: un `DELETE ... WHERE id IN (...)` de `PURGE_BATCH` filas, un commit por lote y una pausa entre lotes. Sin `LIMIT` en el
  `DELETE` porque SQLite (tests) no lo admite.
- **Con tope de tiempo** (`PURGE_MAX_SECONDS`): si no acaba, lo que falte se purga en la siguiente ejecución.
- **`dry_run=True` solo cuenta**: no borra ni escribe nada.
- Un paso que falla no impide los demás; se registra `purge.failed` y el resultado lleva la nota del error.
- Los logs de cada paso llevan solo recuentos y duraciones, nunca datos personales ni nombres de clave de Redis con valores.

Qué se purga y desde cuándo está en docs/purge.md. Las filas de `session_token` anteriores a la columna `datetime_expires` tienen caducidad
desconocida: solo se borran las de local y worker (por edad) y las de usuario creadas antes que la reserva vigente más antigua; el resto se cuenta en la nota. Las claves de Redis solo se **vigilan**: con `noeviction` y Celery usando claves sin TTL
(colas, `unacked`), borrar a ciegas dejaría sin tareas o sin emails.
"""
import datetime
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

import globals as g
from sqlalchemy import func, select

from db import commit, rollback
from models.booking import BookingModel
from models.local import LocalModel
from models.local_retention_settings import LocalRetentionSettingsModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.privacy_request import PrivacyRequestModel
from models.reminder import ReminderModel
from models.reminder_catalog import REMINDER_SENT, REMINDER_TERMINAL_SKIPPED
from models.session_token import SessionTokenModel
from models.user_session import UserSessionModel

LOG_FILE_RE = re.compile(r'^(app|celery|reminders|error)-(\d{4}-\d{2}-\d{2})\.jsonl$')
REPORT_ROTATED_RE = re.compile(r'\.(\d{8}_\d{6})(\.[A-Za-z0-9]+)?$')
# Claves de Redis sin TTL que son normales: broker de Celery (colas, kombu), sus resultados y las respuestas de control (`<uuid>.reply.celery.pidbox`)
REDIS_EXPECTED_NO_TTL = ('celery', 'priority', 'default', 'reminders', '_kombu.', 'unacked', 'celery-task-meta-', 'celery-taskset-meta-')
REDIS_EXPECTED_SUFFIXES = ('.pidbox',)
STEPS = ('logs', 'reports', 'tokens', 'reminders', 'bookings', 'telemetry', 'redis')
ABSOLUTE_MIN_MONTHS = 6  # suelo fijo en código: ni una variable de entorno ni una fila de la BD pueden acortar el plazo por debajo
TELEMETRY_MIN_DAYS = 90  # suelo de la retención de telemetría: la comparación semana contra semana y las ventanas de mantenimiento necesitan semanas de datos


@dataclass
class StepResult:
    name: str
    found: int = 0       # cuántos hay caducados (en dry-run, lo que se borraría)
    deleted: int = 0
    seconds: float = 0.0
    note: str = ''


class _Budget:
    """Tiempo que queda a la ejecución entera."""

    def __init__(self, seconds, clock=time.monotonic):
        self.clock, self.deadline = clock, clock() + seconds

    @property
    def expired(self):
        return self.clock() >= self.deadline


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _log_dir():
    return os.getenv('LOG_DIR', g.LOG_DIR)


def _delete_files(candidates: Iterable[str], dry_run) -> tuple:
    found = deleted = 0
    for path in candidates:
        found += 1
        if dry_run:
            continue
        try:
            os.remove(path)
            deleted += 1
        except FileNotFoundError:
            pass  # otro proceso (el otro servidor, un reintento) ya lo borró
    return found, deleted


def purge_logs(now, dry_run, budget=None) -> StepResult:
    """Ficheros diarios `<servicio>-AAAA-MM-DD.jsonl` más viejos que `PURGE_LOG_DAYS` (por la fecha del nombre, en UTC). Nunca el de hoy."""
    result = StepResult('logs')
    directory = _log_dir()
    if not os.path.isdir(directory):
        result.note = 'sin carpeta de logs'
        return result
    limit = now.date() - datetime.timedelta(days=g.PURGE_LOG_DAYS)
    old = []
    for name in os.listdir(directory):
        m = LOG_FILE_RE.match(name)
        if m and datetime.date.fromisoformat(m.group(2)) < limit:
            old.append(os.path.join(directory, name))
    result.found, result.deleted = _delete_files(old, dry_run)
    return result


def purge_reports(now, dry_run, budget=None) -> StepResult:
    """Informes del frontend ya rotados (`reports.AAAAMMDD_HHMMSS.json`) más viejos que `PURGE_REPORT_DAYS`, y temporales `.tmp` de más de un día."""
    from helpers.ReportController import getReportsFile
    result = StepResult('reports')
    reports_file = getReportsFile()
    directory = os.path.dirname(reports_file) or '.'
    if not os.path.isdir(directory):
        result.note = 'sin carpeta de informes'
        return result
    base = os.path.splitext(os.path.basename(reports_file))[0]
    limit = now - datetime.timedelta(days=g.PURGE_REPORT_DAYS)
    stale_tmp = now - datetime.timedelta(days=1)
    old = []
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if not name.startswith(base + '.'):
            continue
        if name.endswith('.tmp'):
            if datetime.datetime.utcfromtimestamp(os.path.getmtime(path)) < stale_tmp:
                old.append(path)
            continue
        m = REPORT_ROTATED_RE.search(name)
        if m and datetime.datetime.strptime(m.group(1), '%Y%m%d_%H%M%S') < limit:
            old.append(path)
    result.found, result.deleted = _delete_files(old, dry_run)
    return result


def _delete_in_batches(name, model, key, condition, dry_run, budget, sleep=time.sleep) -> StepResult:
    """Borra lo que cumple `condition` en lotes de `PURGE_BATCH`; en dry-run solo cuenta."""
    result = StepResult(name)
    if dry_run:
        result.found = model.query.filter(condition).count()
        return result
    while True:
        if budget is not None and budget.expired:
            result.note = 'tope de tiempo alcanzado; sigue en la próxima ejecución'
            break
        ids = [row[0] for row in model.query.with_entities(key).filter(condition).limit(g.PURGE_BATCH).all()]
        if not ids:
            break
        try:
            removed = model.query.filter(key.in_(ids)).delete(synchronize_session=False)
            commit()
        except Exception:
            rollback()
            raise
        result.found += len(ids)
        result.deleted += removed
        if len(ids) < g.PURGE_BATCH:
            break
        sleep(g.PURGE_PAUSE_MS / 1000)
    return result


def purge_tokens(now, dry_run, budget=None) -> StepResult:
    """Filas de `session_token` cuyo JWT caducó hace más de `PURGE_TOKEN_GRACE_DAYS`. Un token revocado ya no tiene fila (se borra al revocarlo)."""
    cutoff = now - datetime.timedelta(days=g.PURGE_TOKEN_GRACE_DAYS)
    result = _delete_in_batches('tokens', SessionTokenModel, SessionTokenModel.id, SessionTokenModel.datetime_expires < cutoff, dry_run, budget)
    # Filas anteriores a #215 (sin caducidad guardada). Solo las de local y worker, cuya vida es conocida (EXPIRE_TOKEN días como mucho): se
    # borran cuando son bastante más viejas que eso. Las de usuario (caducan al acabar su reserva) y las de admin (días a medida) no se tocan.
    legacy_age = max(g.PURGE_LEGACY_TOKEN_DAYS, g.EXPIRE_TOKEN + g.PURGE_TOKEN_GRACE_DAYS)
    legacy_cutoff = now - datetime.timedelta(days=legacy_age)
    sessions = [row[0] for row in UserSessionModel.query.with_entities(UserSessionModel.id).filter(UserSessionModel.user.in_((g.LOCAL_ROLE, g.WORKER_ROLE))).all()]
    legacy = SessionTokenModel.datetime_expires.is_(None) & SessionTokenModel.name.is_(None) & SessionTokenModel.user_session_id.in_(sessions) & (SessionTokenModel.datetime_created < legacy_cutoff)
    old = _delete_in_batches('tokens', SessionTokenModel, SessionTokenModel.id, legacy, dry_run, budget)
    result.found += old.found
    result.deleted += old.deleted
    result.note = '; '.join(n for n in (result.note, old.note) if n)
    # Tokens de usuario anteriores a #215 (uno por reserva, válido hasta que acaba): no guardan a qué reserva pertenecen, así que no se puede saber
    # cuándo caducaron, pero sí que un token se crea siempre DESPUÉS que su reserva. Uno creado antes que la reserva vigente más antigua no puede
    # ser de ninguna reserva vigente: su cita ya pasó y su JWT caducó. Es el único corte que nunca toca un token vivo (borrar uno vivo lo bloquea).
    cutoff = _legacy_user_token_cutoff(now)
    if cutoff is not None:
        user_sessions = [row[0] for row in UserSessionModel.query.with_entities(UserSessionModel.id).filter(UserSessionModel.user == g.USER_ROLE).all()]
        legacy_user = SessionTokenModel.datetime_expires.is_(None) & SessionTokenModel.name.is_(None) & SessionTokenModel.user_session_id.in_(user_sessions) & (SessionTokenModel.datetime_created < cutoff)
        old_users = _delete_in_batches('tokens', SessionTokenModel, SessionTokenModel.id, legacy_user, dry_run, budget)
        result.found += old_users.found
        result.deleted += old_users.deleted
        result.note = '; '.join(n for n in (result.note, old_users.note, f'tokens de usuario anteriores a {cutoff:%Y-%m-%d} (reserva vigente más antigua menos el margen)') if n)
    expired_links = PrivacyRequestModel.query.filter(PrivacyRequestModel.status == 'sent', PrivacyRequestModel.datetime_expires < now)
    found = expired_links.count()
    result.found += found
    if found and not dry_run:  # el enlace caducado ya no sirve: se borra el identificador cifrado y el hash del token, y la solicitud queda como `expired`
        expired_links.update({'status': 'expired', 'token_hash': None, 'identifier_enc': None, 'phone_enc': None}, synchronize_session=False)
        commit()
        result.deleted += found
    unknown = SessionTokenModel.query.filter(SessionTokenModel.datetime_expires.is_(None)).count()
    if unknown:
        result.note = (result.note + '; ' if result.note else '') + f'{unknown} sin caducidad conocida que se conservan'
    return result


def _legacy_user_token_cutoff(now):
    """Fecha anterior a la cual un token de usuario sin caducidad guardada es seguro borrarlo; `None` si no se puede garantizar.

    Una reserva está vigente si su fin es posterior a `now` menos un día (las reservas guardan hora local; el día de margen cubre cualquier zona).
    Sin reservas vigentes, vale todo lo anterior a ahora menos el margen. Si una reserva vigente no tiene fecha de creación no hay forma de acotar: `None`.
    """
    live = BookingModel.datetime_end > now - datetime.timedelta(days=1)
    if BookingModel.query.filter(live, BookingModel.datetime_created.is_(None)).count():
        return None
    oldest = BookingModel.query.with_entities(func.min(BookingModel.datetime_created)).filter(live).scalar()
    return (oldest or now) - datetime.timedelta(days=g.PURGE_TOKEN_GRACE_DAYS)


def purge_reminders(now, dry_run, budget=None) -> StepResult:
    """Recordatorios terminales (enviados o descartados) cuya cita fue hace más de `PURGE_REMINDER_DAYS`. Los vivos (`pending`, `sending`) nunca."""
    cutoff = now - datetime.timedelta(days=g.PURGE_REMINDER_DAYS)
    terminal = (REMINDER_SENT,) + tuple(REMINDER_TERMINAL_SKIPPED)
    condition = (ReminderModel.status.in_(terminal)) & (ReminderModel.appointment_start < cutoff)
    return _delete_in_batches('reminders', ReminderModel, ReminderModel.id, condition, dry_run, budget)


def months_ago(moment: datetime.datetime, months: int) -> datetime.datetime:
    """`moment` menos `months` meses de calendario (el día se acota al último del mes si hace falta: 31 de mayo - 3 meses = 28 de febrero)."""
    index = moment.year * 12 + (moment.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    last_day = (datetime.date(year + (month == 12), month % 12 + 1, 1) - datetime.timedelta(days=1)).day
    return moment.replace(year=year, month=month, day=min(moment.day, last_day))


def booking_retention_months(local_id: str, configured: Dict[str, int]) -> int:
    """Meses de conservación de las reservas de un local: el suyo si tiene fila en `local_retention_settings`, si no el de `RETENTION_BOOKING_MONTHS`;
    siempre acotado a `RETENTION_BOOKING_MONTHS_MIN..MAX` (un valor suelto en la BD no puede acortar el plazo hasta borrar reservas recientes)."""
    months = configured.get(local_id, g.RETENTION_BOOKING_MONTHS)
    return max(ABSOLUTE_MIN_MONTHS, g.RETENTION_BOOKING_MONTHS_MIN, min(g.RETENTION_BOOKING_MONTHS_MAX, months))


def _belongs_to_local(local_id: str):
    """Condición SQL «la reserva es de este local»: por el peluquero (grupo de trabajo), o, si no tiene peluquero, por el grupo de trabajo de sus servicios (igual
    que resuelve el local el ETL)."""
    workers = select(WorkGroupWorkerModel.worker_id).join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id).where(WorkGroupModel.local_id == local_id)
    by_service = (select(ServiceBookingModel.booking_id).join(ServiceModel, ServiceModel.id == ServiceBookingModel.service_id)
                  .join(WorkGroupModel, WorkGroupModel.id == ServiceModel.work_group_id).where(WorkGroupModel.local_id == local_id))
    return (BookingModel.worker_id.isnot(None) & BookingModel.worker_id.in_(workers)) | (BookingModel.worker_id.is_(None) & BookingModel.id.in_(by_service))


def _belongs_to_any_local():
    """Como `_belongs_to_local` pero para cualquier local: sirve para contar las reservas que no pertenecen a ninguno."""
    workers = select(WorkGroupWorkerModel.worker_id).join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
    by_service = (select(ServiceBookingModel.booking_id).join(ServiceModel, ServiceModel.id == ServiceBookingModel.service_id)
                  .join(WorkGroupModel, WorkGroupModel.id == ServiceModel.work_group_id))
    return (BookingModel.worker_id.isnot(None) & BookingModel.worker_id.in_(workers)) | (BookingModel.worker_id.is_(None) & BookingModel.id.in_(by_service))


def purge_bookings(now, dry_run, budget=None, sleep=time.sleep) -> StepResult:
    """Borra las reservas cuya cita terminó hace más de los meses de conservación de su local (18 por defecto, #220): la fila entera, con nombre, correo, teléfono y
    comentario. Sus hechos (sin datos personales) ya están en el almacén y las consultas históricas se hacen allí.

    **Solo borra una reserva cuyo hecho esté en el almacén y coincida en estado y hora de la cita** (`verified_booking_ids`): si no hay almacén configurado no borra
    nada, y las que el ETL aún no copió (o no pudo asignar a un local) se cuentan en la nota y se conservan. Recorre por local y por id (`id > último`), así lo no
    verificable no se reprocesa en bucle dentro de la misma ejecución. `service_booking` se borra a mano además de por cascada, por si la migración
    `retention-M1` aún no está aplicada; `reminder`, `reminder_consent` y `booking_staff_creation` se van por su `ON DELETE CASCADE`."""
    from helpers import WarehouseEtl
    result = StepResult('bookings')
    engine = WarehouseEtl.warehouse_engine()
    if engine is None:
        result.note = 'sin almacén (WAREHOUSE_DATABASE_URI): no se borra ninguna reserva'
        return result
    configured = {row.local_id: row.booking_pii_months for row in LocalRetentionSettingsModel.query.all()}
    unverified = 0
    for (local_id,) in LocalModel.query.with_entities(LocalModel.id).order_by(LocalModel.id).all():
        cutoff = months_ago(now, booking_retention_months(local_id, configured))
        last_id = 0
        while True:
            if budget is not None and budget.expired:
                result.note = 'tope de tiempo alcanzado; sigue en la próxima ejecución'
                break
            rows = (BookingModel.query.join(StatusModel, StatusModel.id == BookingModel.status_id)
                    .with_entities(BookingModel.id, StatusModel.status, BookingModel.datetime_init, BookingModel.datetime_end, BookingModel.datetime_updated)
                    .filter(BookingModel.id > last_id, BookingModel.datetime_end < cutoff, BookingModel.datetime_init < cutoff, _belongs_to_local(local_id))
                    .order_by(BookingModel.id).limit(g.PURGE_BATCH).all())
            if not rows:
                break
            last_id = rows[-1][0]
            # El local del hecho en el almacén (el que decidió el ETL) debe ser el de este bucle: así el plazo aplicado es el de ese local y no el de otro.
            ok = WarehouseEtl.verified_for_deletion(engine, [(r[0], local_id, r[1], r[2], r[3], r[4]) for r in rows])
            unverified += len(rows) - len(ok)
            result.found += len(ok)
            if ok and not dry_run:
                ids = sorted(ok)
                try:
                    ServiceBookingModel.query.filter(ServiceBookingModel.booking_id.in_(ids)).delete(synchronize_session=False)
                    result.deleted += BookingModel.query.filter(BookingModel.id.in_(ids), BookingModel.datetime_end < cutoff).delete(synchronize_session=False)  # repite el corte: nada cambió entre medias
                    commit()
                except Exception:
                    rollback()
                    raise
            if len(rows) < g.PURGE_BATCH:
                break
            if not dry_run:
                sleep(g.PURGE_PAUSE_MS / 1000)
    # Reservas caducadas que ningún local reclama (el ETL tampoco las asigna): se conservan siempre, y se cuentan para que no pasen inadvertidas.
    orphans = BookingModel.query.filter(BookingModel.datetime_end < months_ago(now, g.RETENTION_BOOKING_MONTHS), ~_belongs_to_any_local()).count()
    notes = [n for n in (result.note,
                         f'{unverified} caducadas sin copia verificada en el almacén (se conservan)' if unverified else '',
                         f'{orphans} caducadas sin local asignable (se conservan: revisar a mano)' if orphans else '') if n]
    result.note = '; '.join(notes)
    return result


def purge_telemetry(now, dry_run, budget=None, sleep=time.sleep) -> StepResult:
    """Telemetría técnica (#225) con más de `TELEMETRY_RETENTION_DAYS` (3 años; suelo de 90 días): filas de las tablas `tel_*` del almacén cuya hora es anterior.
    Se borra por tramos de un día (una sentencia y un commit por tramo y tabla, con pausa) porque SQLite (tests) no admite `DELETE ... LIMIT`. No tiene datos
    personales; los desplazamientos de lectura de logs (`tel_log_offset`) no son una serie temporal y los poda la propia agregación."""
    from sqlalchemy import delete
    from helpers.TelemetrySchema import TIME_SERIES
    from helpers.WarehouseEtl import warehouse_engine
    result = StepResult('telemetry')
    engine = warehouse_engine()
    if engine is None:
        result.note = 'sin almacén (WAREHOUSE_DATABASE_URI vacío): nada que purgar'
        return result
    cutoff = now.replace(minute=0, second=0, microsecond=0) - datetime.timedelta(days=max(g.TELEMETRY_RETENTION_DAYS, TELEMETRY_MIN_DAYS))
    for table in TIME_SERIES:
        while True:
            if budget is not None and budget.expired:
                result.note = 'tope de tiempo alcanzado; sigue en la próxima ejecución'
                return result
            with engine.begin() as conn:
                oldest = conn.execute(select(func.min(table.c.hour)).where(table.c.hour < cutoff)).scalar()
                if oldest is None:
                    break
                upper = min(cutoff, oldest.replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(days=1))
                condition = (table.c.hour < upper)
                if dry_run:
                    result.found += conn.execute(select(func.count()).select_from(table).where(table.c.hour < cutoff)).scalar() or 0
                    break
                removed = conn.execute(delete(table).where(condition)).rowcount
            result.found += removed
            result.deleted += removed
            sleep(g.PURGE_PAUSE_MS / 1000)
    return result


def purge_redis(now, dry_run, budget=None, redis_connection=None) -> StepResult:
    """Solo vigila: cuenta las claves sin TTL que no son del broker de Celery. No borra nada (ni en modo real)."""
    result = StepResult('redis')
    if redis_connection is None:
        from helpers.Database import create_redis_connection
        redis_connection = create_redis_connection()
    if redis_connection is None:
        result.note = 'Redis no disponible (modo de prueba)'
        return result
    prefixes = {}
    for key in redis_connection.scan_iter(count=500):
        name = key.decode() if isinstance(key, bytes) else str(key)
        if name.startswith(REDIS_EXPECTED_NO_TTL) or name.endswith(REDIS_EXPECTED_SUFFIXES) or redis_connection.ttl(key) != -1:
            continue
        prefix = re.split(r'[:_.-]', name, maxsplit=1)[0][:20]
        prefixes[prefix] = prefixes.get(prefix, 0) + 1
    result.found = sum(prefixes.values())
    if result.found:
        result.note = 'claves sin TTL inesperadas (solo aviso, no se borran): ' + ', '.join(f'{p}*={n}' for p, n in sorted(prefixes.items())[:10])
    return result


_STEP_FUNCTIONS: Dict[str, Callable] = {'logs': purge_logs, 'reports': purge_reports, 'tokens': purge_tokens, 'reminders': purge_reminders, 'bookings': purge_bookings,
                                        'telemetry': purge_telemetry, 'redis': purge_redis}


def run_purge(dry_run=True, steps: Optional[Iterable[str]] = None, now=None, uuid=None) -> List[StepResult]:
    """Ejecuta los pasos pedidos (todos por defecto), registra cada uno y un resumen, y devuelve los resultados."""
    # Sin pasos explícitos, `bookings` (borra datos de clientes) solo entra si `PURGE_BOOKINGS_ENABLED`; pedido con `--step bookings` corre siempre.
    # `telemetry` solo entra por defecto si `TELEMETRY_ENABLED` (sin las tablas de la migración M1 la purga fallaría cada día); pedido con `--step telemetry` corre siempre.
    chosen = list(steps) if steps else [s for s in STEPS if (s != 'bookings' or g.PURGE_BOOKINGS_ENABLED) and (s != 'telemetry' or g.TELEMETRY_ENABLED)]
    unknown = [s for s in chosen if s not in _STEP_FUNCTIONS]
    if unknown:
        raise ValueError(f'paso de purga desconocido: {", ".join(unknown)}')
    now = now or _utcnow()
    budget = _Budget(g.PURGE_MAX_SECONDS)
    started = time.monotonic()
    results = []
    for name in chosen:
        step_started = time.monotonic()
        try:
            result = _STEP_FUNCTIONS[name](now, dry_run, budget)
        except Exception as e:
            result = StepResult(name, note=f'error: {type(e).__name__}')
            g.log('Purge step failed.', level='ERROR', uuid=uuid, error=e, event='purge.failed', step=name, dry_run=dry_run)
        result.seconds = round(time.monotonic() - step_started, 3)
        results.append(result)
        g.log(f'Purge step {name} finished.', uuid=uuid, event='purge.step', step=name, dry_run=dry_run, found=result.found,
              deleted=result.deleted, seconds=result.seconds, note=result.note or None)
    g.log('Purge finished.', uuid=uuid, event='purge.run', dry_run=dry_run, steps=chosen, found=sum(r.found for r in results),
          deleted=sum(r.deleted for r in results), seconds=round(time.monotonic() - started, 3))
    return results
