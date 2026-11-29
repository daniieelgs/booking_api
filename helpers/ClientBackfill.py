"""Relleno de clientes (F1.3): crea un `client` por (local, teléfono normalizado) a partir de las reservas existentes y
rellena `booking.client_id`. La lógica vive aquí para poder probarla; `scripts/backfill_clients.py` es solo la línea de
comandos.

Pensado para correr sobre la BD de producción compartida sin molestar:
- Lotes acotados por id (`id > último`), una transacción corta por lote y una pausa entre lotes.
- Idempotente: solo toca reservas con `client_id` NULL y reutiliza los clientes que ya existen, así que repetirlo no
  cambia nada (y puede convivir con F1.4, que crea clientes al reservar: una carrera se resuelve releyendo).
- `dry_run` no escribe nada y devuelve el mismo resumen (con lo que habría hecho).
- No toca el consentimiento ni calcula frecuencias: los clientes del relleno son solo identidad (rev. 5/6 del diseño).
"""
import datetime
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Set, Tuple

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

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
    batches: int = 0
    dry_run: bool = False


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
        batch = (db.session.query(BookingModel.id, BookingModel.client_tlf, BookingModel.worker_id)
                 .filter(BookingModel.client_id.is_(None), BookingModel.id > last_id)
                 .order_by(BookingModel.id).limit(batch_size).all())
        if not batch:
            break
        last_id = batch[-1][0]
        summary.batches += 1
        locals_by_worker = _locals_by_worker({worker for _, _, worker in batch if worker is not None})

        by_key: Dict[Tuple[str, str], list] = {}
        for booking_id, tlf, worker_id in batch:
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
            for key, booking_ids in by_key.items():
                if dry_run:
                    summary.linked += len(booking_ids)
                    continue
                updated = (BookingModel.query.filter(BookingModel.id.in_(booking_ids), BookingModel.client_id.is_(None))
                           .update({'client_id': clients[key]}, synchronize_session=False))
                summary.linked += updated
            if not dry_run:
                try:
                    commit()
                except Exception:
                    rollback()
                    raise
        if len(batch) == batch_size and pause_seconds:
            sleep(pause_seconds)
    return summary
