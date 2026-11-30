"""Relleno de clientes (F1.3): crea un `client` por (local, teléfono normalizado) a partir de las reservas existentes y
rellena `booking.client_id`. La lógica vive aquí para poder probarla; `scripts/backfill_clients.py` es solo la línea de
comandos.

Pensado para correr sobre la BD de producción compartida sin molestar:
- Lotes acotados por id (`id > último`), una transacción corta por lote y una pausa entre lotes.
- Idempotente: solo toca reservas con `client_id` NULL y reutiliza los clientes que ya existen, así que repetirlo no
  cambia nada (y puede convivir con F1.4, que crea clientes al reservar: una carrera se resuelve releyendo).
- `dry_run` no escribe nada y devuelve el mismo resumen (con lo que habría hecho).
- **No toca `booking.datetime_updated`.** En la BD real, el trigger `before_update_booking` hace `SET NEW.datetime_updated = NOW()` en cada
  `UPDATE` de una reserva, así que un enlace "normal" reescribiría la fecha de última modificación de todo el histórico (y en las canceladas
  es la hora real de la cancelación). Se evita con `SET STATEMENT timestamp=<época del valor antiguo> FOR UPDATE ...` de MariaDB: `NOW()`
  devuelve entonces exactamente la hora de reloj que ya tenía la fila, solo para esa sentencia. Antes de confirmar cada lote se relee
  `datetime_updated` y se compara con el original: si algo cambiase, el lote se revierte y el relleno se aborta (#169).
- No toca el consentimiento ni calcula frecuencias: los clientes del relleno son solo identidad (rev. 5/6 del diseño).
"""
import datetime
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Set, Tuple

import pytz
from sqlalchemy import bindparam, func, text
from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import addAndCommit, commit, db, rollback
from helpers.PhoneHelper import normalize_phone
from models.booking import BookingModel
from models.client import ClientModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel

DEFAULT_BATCH_SIZE = 500
DEFAULT_PAUSE_SECONDS = 0.2
CREATE_RETRIES = 3


@dataclass
class BackfillSummary:
    """Qué hizo (o habría hecho, con `dry_run`) una ejecución."""
    scanned: int = 0  # reservas sin cliente revisadas
    linked: int = 0  # reservas a las que se asignó (o se asignaría) un cliente
    clients_created: int = 0  # clientes nuevos (o que se crearían)
    no_phone: int = 0  # sin teléfono
    invalid_phone: int = 0  # teléfono que no es un móvil utilizable
    no_local: int = 0  # sin worker o con un worker que no se resuelve a un único local
    updated_not_preserved: int = 0  # enlazadas sin poder conservar `datetime_updated` (columna a NULL: no ocurre en producción)
    batches: int = 0
    dry_run: bool = False


def _is_mysql() -> bool:
    return db.engine.dialect.name in ('mysql', 'mariadb')


def _epoch(moment: datetime.datetime) -> int:
    """Época UNIX que hace que `NOW()` del servidor de BD devuelva esa hora de reloj (la zona del servidor es `DATABASE_TIMEZONE`)."""
    return int(pytz.timezone(app_globals.DATABASE_TIMEZONE).localize(moment).timestamp())


def _link_bookings(client_id: int, rows, summary: BackfillSummary) -> int:
    """Pone `client_id` a las reservas `rows` (`[(id, datetime_updated)]`) sin cambiar su `datetime_updated`. Devuelve cuántas enlazó.

    En MariaDB cada grupo de reservas con el mismo `datetime_updated` va en un `UPDATE` con `SET STATEMENT timestamp=...` (ver la cabecera
    del módulo). En otros motores (los tests con SQLite no tienen el trigger) basta el `UPDATE` normal.
    """
    if not _is_mysql():
        ids = [booking_id for booking_id, _ in rows]
        return (BookingModel.query.filter(BookingModel.id.in_(ids), BookingModel.client_id.is_(None))
                .update({'client_id': client_id}, synchronize_session=False))
    linked = 0
    by_moment = defaultdict(list)
    for booking_id, updated in rows:
        by_moment[updated].append(booking_id)
    statement = text('UPDATE booking SET client_id = :client WHERE id IN :ids AND client_id IS NULL').bindparams(
        bindparam('ids', expanding=True))
    for updated, ids in by_moment.items():
        sql = statement
        if updated is None:  # sin fecha que conservar: el trigger pondrá NOW() (no ocurre en producción: la columna no tiene NULL)
            summary.updated_not_preserved += len(ids)
        else:
            sql = text('SET STATEMENT timestamp=%d FOR %s' % (_epoch(updated), statement.text)).bindparams(
                bindparam('ids', expanding=True))
        linked += db.session.execute(sql, {'client': client_id, 'ids': ids}).rowcount
    return linked


def _check_updated_untouched(expected: dict) -> None:
    """Relee `datetime_updated` de las reservas tocadas y lo compara con el original; si difiere, lanza (el llamador revierte el lote)."""
    changed = []
    ids = list(expected)
    for start in range(0, len(ids), 500):
        for booking_id, updated in db.session.query(BookingModel.id, BookingModel.datetime_updated).filter(
                BookingModel.id.in_(ids[start:start + 500])):
            if updated != expected[booking_id] and expected[booking_id] is not None:
                changed.append(booking_id)
    if changed:
        raise RuntimeError('el relleno habría cambiado datetime_updated de %d reservas (p. ej. %s): lote revertido, relleno abortado'
                           % (len(changed), sorted(changed)[:5]))


def _locals_by_worker(worker_ids) -> Dict[int, Optional[str]]:
    """{worker_id: local_id} en una consulta; `None` si el worker está en locales distintos (ambiguo) o en ninguno."""
    rows = (db.session.query(WorkGroupWorkerModel.worker_id, func.min(WorkGroupModel.local_id),
                             func.max(WorkGroupModel.local_id))
            .join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
            .filter(WorkGroupWorkerModel.worker_id.in_(worker_ids))
            .group_by(WorkGroupWorkerModel.worker_id).all())
    return {worker_id: (low if low == high else None) for worker_id, low, high in rows}


def _existing_clients(keys: Set[Tuple[str, str]]) -> Dict[Tuple[str, str], int]:
    found = {}
    for local_id in {local for local, _ in keys}:
        phones = [phone for local, phone in keys if local == local_id]
        for client in ClientModel.query.filter(ClientModel.local_id == local_id, ClientModel.phone_norm.in_(phones)):
            found[(client.local_id, client.phone_norm)] = client.id
    return found


def _ensure_clients(keys: Set[Tuple[str, str]], summary: BackfillSummary, would_create: Set[Tuple[str, str]],
                    dry_run: bool) -> Dict[Tuple[str, str], int]:
    """Ids de los clientes de `keys`, creando los que faltan (en `dry_run` solo los cuenta)."""
    clients = _existing_clients(keys)
    missing = keys - set(clients)
    if dry_run:
        new = missing - would_create
        summary.clients_created += len(new)
        would_create |= new
        return clients
    for _ in range(CREATE_RETRIES):
        if not missing:
            break
        try:
            addAndCommit(*[ClientModel(local_id=local, phone_norm=phone) for local, phone in sorted(missing)])
            summary.clients_created += len(missing)
        except IntegrityError:
            pass  # otro proceso creó alguno a la vez: se relee y se reintenta solo con los que falten
        clients = _existing_clients(keys)
        missing = keys - set(clients)
    if missing:
        raise RuntimeError('no se pudieron crear los clientes: %s' % sorted(missing))
    return clients


def backfill_clients(batch_size: int = DEFAULT_BATCH_SIZE, pause_seconds: float = DEFAULT_PAUSE_SECONDS,
                     dry_run: bool = False, local_id: Optional[str] = None,
                     sleep: Callable[[float], None] = time.sleep) -> BackfillSummary:
    """Crea los clientes que faltan y rellena `booking.client_id`. Devuelve el resumen. `local_id` limita a un local."""
    if batch_size < 1:
        raise ValueError('batch_size debe ser positivo')
    summary = BackfillSummary(dry_run=dry_run)
    would_create: Set[Tuple[str, str]] = set()
    last_id = 0
    while True:
        batch = (db.session.query(BookingModel.id, BookingModel.client_tlf, BookingModel.worker_id, BookingModel.datetime_updated)
                 .filter(BookingModel.client_id.is_(None), BookingModel.id > last_id)
                 .order_by(BookingModel.id).limit(batch_size).all())
        if not batch:
            break
        last_id = batch[-1][0]
        summary.batches += 1
        locals_by_worker = _locals_by_worker({worker for _, _, worker, _ in batch if worker is not None})
        updated_before = {booking_id: updated for booking_id, _, _, updated in batch}

        by_key: Dict[Tuple[str, str], list] = {}
        for booking_id, tlf, worker_id, _updated in batch:
            owner = locals_by_worker.get(worker_id)
            if local_id is not None and owner is not None and owner != local_id:
                continue  # reserva de otro local: ni se revisa
            summary.scanned += 1
            if not tlf or not str(tlf).strip():
                summary.no_phone += 1
                continue
            phone = normalize_phone(tlf)
            if phone is None:
                summary.invalid_phone += 1
                continue
            if owner is None:
                summary.no_local += 1
                continue
            by_key.setdefault((owner, phone), []).append(booking_id)

        if by_key:
            clients = _ensure_clients(set(by_key), summary, would_create, dry_run)
            touched = {}
            try:
                for key, booking_ids in by_key.items():
                    if dry_run:
                        summary.linked += len(booking_ids)
                        continue
                    summary.linked += _link_bookings(clients[key], [(i, updated_before[i]) for i in booking_ids], summary)
                    touched.update({i: updated_before[i] for i in booking_ids})
                if not dry_run:
                    _check_updated_untouched(touched)  # antes de confirmar: si algo cambió, se revierte el lote entero
                    commit()
            except Exception:
                rollback()
                raise
        if len(batch) == batch_size and pause_seconds:
            sleep(pause_seconds)
    return summary
