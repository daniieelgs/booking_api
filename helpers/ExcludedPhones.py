"""Teléfonos excluidos de los recordatorios (#177): los que no identifican a un cliente de un local.

Son números de prueba, números del propio salón al apuntar citas de sus clientes y números de relleno que pone quien no
quiere dar el suyo. Meter uno en la lista equivale a que ese número no existiera como cliente (ver
`models/excluded_phone.py` y `helpers/ReminderController.py`). La lista es por local y la única fuente de verdad: las
reservas siguen enlazadas a su `client` (que simplemente no cuenta), así que quitar un número de la lista lo revierte todo.

La clave es el teléfono normalizado (`normalize_phone`); un número que no es un móvil utilizable (por ejemplo `000000000`)
se guarda con sus dígitos: no genera `client` ni WhatsApp de por sí, pero queda anotado por si cambian las reglas.
Es independiente de las bajas (`blocked_email`, `blocked_phone`).
"""
import datetime
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Set

from db import db
from helpers.PhoneHelper import normalize_phone
from models.excluded_phone import ExcludedPhoneModel
from models.local import LocalModel

REASON_MAX_LENGTH = 100
PHONE_MAX_LENGTH = 20
CHUNK = 500


class ExcludedPhoneError(Exception):
    """Algo que el operador debe corregir (local desconocido, teléfono ilegible, motivo vacío...). El mensaje se muestra tal cual."""


@dataclass
class ExcludedResult:
    action: str
    local_id: str
    dry_run: bool = False
    added: int = 0
    already: int = 0
    removed: int = 0
    not_listed: List[str] = field(default_factory=list)  # `remove` de algo que no estaba en la lista
    unusable: List[str] = field(default_factory=list)  # teléfonos que no se pudieron leer


def phone_key(raw) -> Optional[str]:
    """Clave con la que se guarda un teléfono: normalizado, o solo sus dígitos si no es un móvil utilizable. `None` si no es un número."""
    normalized = normalize_phone(raw)
    if normalized:
        return normalized
    digits = re.sub(r'[\s\-.()+]', '', str(raw or ''))
    if digits.isascii() and digits.isdigit() and len(digits) <= PHONE_MAX_LENGTH:
        return digits
    return None


def excluded_among(local_id: str, phones: Iterable[str], session=None) -> Set[str]:
    """Cuáles de esos teléfonos (ya normalizados) están en la lista del local. Una sola consulta `IN` por lote."""
    wanted = {p for p in phones if p}
    if not wanted:
        return set()
    session = session if session is not None else db.session
    wanted = sorted(wanted)
    found = set()
    for start in range(0, len(wanted), CHUNK):  # lotes: SQLite limita las variables de una consulta
        found.update(p for (p,) in session.query(ExcludedPhoneModel.phone_norm)
                     .filter(ExcludedPhoneModel.local_id == local_id,
                             ExcludedPhoneModel.phone_norm.in_(wanted[start:start + CHUNK])))
    return found


def is_excluded(local_id: str, phone: Optional[str], session=None) -> bool:
    return bool(phone) and phone in excluded_among(local_id, [phone], session)


def _local(local_id):
    if db.session.get(LocalModel, local_id) is None:
        raise ExcludedPhoneError('el local %r no existe' % (local_id,))


def _commit(dry_run):
    if dry_run:
        db.session.rollback()
    else:
        db.session.commit()


def add(local_id: str, phones: Iterable[str], reason: str, dry_run: bool = False,
        now: Optional[datetime.datetime] = None) -> ExcludedResult:
    """Añade teléfonos a la lista del local con un motivo (texto libre). Idempotente: los que ya están no se tocan."""
    reason = (reason or '').strip()
    if not reason:
        raise ExcludedPhoneError('indica el motivo (por ejemplo "test", "salon" o "relleno")')
    if len(reason) > REASON_MAX_LENGTH:
        raise ExcludedPhoneError('el motivo admite como máximo %d caracteres' % REASON_MAX_LENGTH)
    _local(local_id)
    now = now if now is not None else datetime.datetime.utcnow()
    result = ExcludedResult('add', local_id, dry_run)
    keys = {}
    for raw in phones:
        key = phone_key(raw)
        if key is None:
            result.unusable.append(str(raw))
        else:
            keys[key] = raw
    present = excluded_among(local_id, keys)
    for key in sorted(keys):
        if key in present:
            result.already += 1
        else:
            db.session.add(ExcludedPhoneModel(local_id=local_id, phone_norm=key, reason=reason, datetime_created=now))
            result.added += 1
    _commit(dry_run)
    return result


def remove(local_id: str, phones: Iterable[str], dry_run: bool = False) -> ExcludedResult:
    """Quita teléfonos de la lista del local. Las reservas vuelven a contar con ese teléfono en cuanto se quita."""
    _local(local_id)
    result = ExcludedResult('remove', local_id, dry_run)
    keys = set()
    for raw in phones:
        key = phone_key(raw)
        if key is None:
            result.unusable.append(str(raw))
        else:
            keys.add(key)
    present = excluded_among(local_id, keys)
    result.not_listed = sorted(keys - present)
    if present:
        result.removed = (ExcludedPhoneModel.query
                          .filter(ExcludedPhoneModel.local_id == local_id, ExcludedPhoneModel.phone_norm.in_(present))
                          .delete(synchronize_session=False))
    _commit(dry_run)
    return result


def list_excluded(local_id: str):
    """`[(teléfono, motivo, momento)]` de la lista del local, por orden de alta."""
    _local(local_id)
    return (db.session.query(ExcludedPhoneModel.phone_norm, ExcludedPhoneModel.reason, ExcludedPhoneModel.datetime_created)
            .filter(ExcludedPhoneModel.local_id == local_id)
            .order_by(ExcludedPhoneModel.datetime_created, ExcludedPhoneModel.id).all())
