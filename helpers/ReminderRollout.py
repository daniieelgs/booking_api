"""Herramientas del despliegue gradual de recordatorios (F1.9): inscribir clientes a mano, avanzar 25 % -> 50 % -> 100 % por
frecuencia y retroceder una etapa. La lógica vive aquí para poder probarla; `scripts/reminder_rollout.py` es la línea de comandos.

Cómo se decide quién recibe (`local_reminder_settings.rollout_mode`):

- `allowlist`: solo los clientes inscritos a mano (`allow`).
- `percent`: los inscritos (a mano o por etapa). `advance` inscribe a los clientes **más frecuentes** hasta el porcentaje.
- `all`: todos, sin inscripción.

La inscripción (`reminder_enrollment`) es **persistente y auditable**: guarda el canal, de dónde vino (`allowlist`, `percent-25`,
`percent-50`, `percent-100`) y cuándo (`datetime_created`). Subir el porcentaje **solo añade** inscripciones: nadie sale ni cambia de
etapa, y no se toca ninguna fila `reminder` ya creada. Retroceder borra únicamente las inscripciones de **esa** etapa.

Puntuación de frecuencia (calculada al vuelo sobre `booking`, no se guarda): en los últimos 12 meses, citas confirmadas o hechas,
por este orden: (1) **meses distintos** con cita, (2) número de citas, (3) cita más reciente; desempate por id de cliente, así el orden
es determinista y repetible. El universo del porcentaje son **todos los clientes del local** (también los que no han reservado en un
año, que quedan al final), no solo los que aceptaron: el 25 % es una cuarta parte de la clientela, y el consentimiento lo comprueba
después el barrido. Los clientes que reserven más tarde no se inscriben solos: hay que repetir `advance` (es lo esperado en un
despliegue supervisado; `all` no necesita inscripción).

Se apoya en `booking.client_id` (que `backfill_clients.py` rellena y la API mantiene siempre); el envío nunca se fía de él: el barrido
resuelve al cliente por el teléfono actual de la reserva.
"""
import datetime
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

import pytz

from db import db
from helpers.ExcludedPhones import excluded_among
from helpers.PhoneHelper import normalize_phone
from globals import CANCELLED_STATUS, CONFIRMED_STATUS, DONE_STATUS
from helpers import ReminderController as rc
from models.client import ClientModel
from models.local import LocalModel
from models.local_reminder_settings import LocalReminderSettingsModel
from models.booking import BookingModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.status import StatusModel

STAGES = (25, 50, 100)  # etapas del despliegue por porcentaje (`source` = `percent-<etapa>`)
SOURCE_ALLOWLIST = 'allowlist'
WINDOW_DAYS = 365  # "12 meses" de la puntuación
COUNTED_STATUSES = (CONFIRMED_STATUS, DONE_STATUS)  # las canceladas y las pendientes de confirmar no cuentan


class RolloutError(Exception):
    """Algo que el operador debe corregir (local desconocido, sin ajustes, etapa inválida...). El mensaje se muestra tal cual."""


@dataclass(frozen=True)
class ClientScore:
    client_id: int
    phone_norm: str
    months: int  # meses distintos con cita en los últimos 12
    bookings: int  # citas en los últimos 12 meses
    last_at: Optional[datetime.datetime]  # cita más reciente en la ventana (hora local de reloj)


@dataclass
class RolloutResult:
    """Qué hizo (o habría hecho, con `dry_run`) una operación."""
    action: str
    local_id: str
    channel: str
    dry_run: bool = False
    universe: int = 0  # clientes del local (solo `advance`)
    target: int = 0  # cuántos deben quedar dentro de la etapa (solo `advance`)
    added: int = 0
    already: int = 0  # ya inscritos
    removed: int = 0
    not_found: List[str] = field(default_factory=list)  # teléfonos sin cliente (o no válidos)
    excluded: List[str] = field(default_factory=list)  # teléfonos de la lista de excluidos: no cuentan como cliente (#177)
    rollout_mode: Optional[str] = None  # ajustes tras la operación
    rollout_percent: Optional[int] = None


# --------------------------------------------------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------------------------------------------------

def _now(now):
    return now if now is not None else datetime.datetime.utcnow()


def _check_channel(channel):
    if channel not in rc.CHANNELS:
        raise RolloutError('canal desconocido: %r (usa %s)' % (channel, ', '.join(rc.CHANNELS)))


def _local(local_id) -> LocalModel:
    local = db.session.get(LocalModel, local_id)
    if local is None:
        raise RolloutError('el local %r no existe' % (local_id,))
    return local


def _settings(local_id) -> LocalReminderSettingsModel:
    """Los ajustes del local; no se crean aquí: es el dueño quien activa los recordatorios de un local a mano."""
    row = LocalReminderSettingsModel.query.filter_by(local_id=local_id).first()
    if row is None:
        raise RolloutError('el local %r no tiene fila en local_reminder_settings: créala primero (ver docs/migrations/README.md)'
                           % (local_id,))
    return row


def _check_stage(stage):
    if stage not in STAGES:
        raise RolloutError('etapa inválida: %r (usa %s)' % (stage, ', '.join(str(s) for s in STAGES)))


def stage_source(stage: int) -> str:
    return 'percent-%d' % stage


def target_size(universe: int, percent: int) -> int:
    """Cuántos clientes entran con un porcentaje: redondeo hacia arriba (con al menos un cliente, el 25 % nunca es 0)."""
    return math.ceil(universe * percent / 100)


def _commit(dry_run):
    if dry_run:
        db.session.rollback()
    else:
        db.session.commit()


# --------------------------------------------------------------------------------------------------------------------
# Puntuación
# --------------------------------------------------------------------------------------------------------------------

def rank_key(score: ClientScore):
    """Orden de la puntuación: más meses, más citas, cita más reciente y, al final, el id (desempate estable)."""
    return (-score.months, -score.bookings, -(score.last_at.timestamp() if score.last_at else float('-inf')), score.client_id)


def frequency_ranking(local_id: str, now: Optional[datetime.datetime] = None) -> List[ClientScore]:
    """Todos los clientes del local, del más al menos frecuente. Determinista: el mismo estado da siempre el mismo orden.

    Los teléfonos excluidos (pruebas, del salón, de relleno) no cuentan como clientes: ni están en el universo del porcentaje ni en el ranking.
    """
    now = _now(now)
    location = _local(local_id).location
    now_local = pytz.utc.localize(now).astimezone(pytz.timezone(location)).replace(tzinfo=None)
    since = now_local - datetime.timedelta(days=WINDOW_DAYS)
    counted = [i for (i,) in db.session.query(StatusModel.id).filter(StatusModel.status.in_(COUNTED_STATUSES))]

    clients = db.session.query(ClientModel.id, ClientModel.phone_norm).filter(ClientModel.local_id == local_id).all()
    skipped = excluded_among(local_id, [phone for _id, phone in clients])
    clients = [(client_id, phone) for client_id, phone in clients if phone not in skipped]
    valid_ids = {client_id for client_id, _phone in clients}
    visits: Dict[int, List[datetime.datetime]] = defaultdict(list)
    if clients and counted:
        for client_id, start in (db.session.query(BookingModel.client_id, BookingModel.datetime_init)
                                 .join(ClientModel, ClientModel.id == BookingModel.client_id)
                                 .filter(ClientModel.local_id == local_id, BookingModel.status_id.in_(counted),
                                         BookingModel.datetime_init >= since, BookingModel.datetime_init <= now_local)):
            if client_id in valid_ids:
                visits[client_id].append(start)

    scores = []
    for client_id, phone in clients:
        starts = visits.get(client_id, [])
        scores.append(ClientScore(client_id, phone, len({(s.year, s.month) for s in starts}), len(starts),
                                  max(starts) if starts else None))
    return sorted(scores, key=rank_key)


# --------------------------------------------------------------------------------------------------------------------
# Inscripciones
# --------------------------------------------------------------------------------------------------------------------

def _enrolled_ids(client_ids: Iterable[int], channel: str) -> set:
    ids = list(client_ids)
    found = set()
    for start in range(0, len(ids), 500):
        found.update(i for (i,) in db.session.query(ReminderEnrollmentModel.client_id)
                     .filter(ReminderEnrollmentModel.channel == channel,
                             ReminderEnrollmentModel.client_id.in_(ids[start:start + 500])))
    return found


def _enroll(client_ids: Sequence[int], channel: str, source: str, now) -> int:
    """Inscribe a los que aún no lo estén (nunca cambia una inscripción existente). Devuelve cuántos añadió."""
    already = _enrolled_ids(client_ids, channel)
    new = [i for i in client_ids if i not in already]
    db.session.add_all([ReminderEnrollmentModel(client_id=i, channel=channel, source=source, datetime_created=now)
                        for i in new])
    db.session.flush()
    return len(new)


def _clients_by_phone(local_id: str, phones: Iterable[str]):
    """`({phone_norm: client}, [teléfonos sin cliente o no válidos])`."""
    found, missing = {}, []
    for raw in phones:
        phone = normalize_phone(raw)
        client = ClientModel.query.filter_by(local_id=local_id, phone_norm=phone).first() if phone else None
        if client is None:
            missing.append(str(raw))
        else:
            found[phone] = client
    return found, missing


def allow(local_id: str, phones: Iterable[str], channel: str = rc.CHANNEL_EMAIL, dry_run: bool = False,
          now: Optional[datetime.datetime] = None) -> RolloutResult:
    """Inscribe a mano a los clientes con esos teléfonos (`source` = `allowlist`). Idempotente.

    Un teléfono de la lista de excluidos no cuenta como cliente: no se inscribe y se informa en `excluded`.
    """
    _check_channel(channel)
    _local(local_id)
    now = _now(now)
    result = RolloutResult('allow', local_id, channel, dry_run)
    found, result.not_found = _clients_by_phone(local_id, phones)
    skipped = excluded_among(local_id, found)
    result.excluded = sorted(skipped)
    ids = [c.id for phone, c in found.items() if phone not in skipped]
    result.added = _enroll(ids, channel, SOURCE_ALLOWLIST, now)
    result.already = len(ids) - result.added
    _commit(dry_run)
    return result


def remove(local_id: str, phones: Iterable[str], channel: str = rc.CHANNEL_EMAIL, dry_run: bool = False) -> RolloutResult:
    """Quita la inscripción (cualquiera que sea su origen) de los clientes con esos teléfonos. No toca los recordatorios ya creados."""
    _check_channel(channel)
    _local(local_id)
    result = RolloutResult('remove', local_id, channel, dry_run)
    found, result.not_found = _clients_by_phone(local_id, phones)
    ids = [c.id for c in found.values()]
    if ids:
        result.removed = (ReminderEnrollmentModel.query
                          .filter(ReminderEnrollmentModel.channel == channel, ReminderEnrollmentModel.client_id.in_(ids))
                          .delete(synchronize_session=False))
    _commit(dry_run)
    return result


def list_enrolled(local_id: str, channel: str = rc.CHANNEL_EMAIL):
    """`[(teléfono, origen, momento)]` de los inscritos del local en el canal, por orden de inscripción."""
    _check_channel(channel)
    _local(local_id)
    return (db.session.query(ClientModel.phone_norm, ReminderEnrollmentModel.source, ReminderEnrollmentModel.datetime_created)
            .join(ClientModel, ClientModel.id == ReminderEnrollmentModel.client_id)
            .filter(ClientModel.local_id == local_id, ReminderEnrollmentModel.channel == channel)
            .order_by(ReminderEnrollmentModel.datetime_created, ReminderEnrollmentModel.id).all())


# --------------------------------------------------------------------------------------------------------------------
# Etapas
# --------------------------------------------------------------------------------------------------------------------

def advance(local_id: str, percent: int, channel: str = rc.CHANNEL_EMAIL, dry_run: bool = False,
            now: Optional[datetime.datetime] = None) -> RolloutResult:
    """Inscribe a los clientes más frecuentes hasta el `percent` % (25, 50 o 100) y pone el local en modo `percent`.

    Solo **añade**: los ya inscritos (a mano o de una etapa anterior) se quedan como están y los recordatorios creados no se tocan.
    No se puede bajar el porcentaje (para eso está `rollback`). Repetir la misma etapa es seguro e inscribe a los clientes
    nuevos que hayan entrado en el top desde la última vez.
    """
    _check_channel(channel)
    _check_stage(percent)
    settings = _settings(local_id)
    now = _now(now)
    if settings.rollout_mode == 'percent' and percent < settings.rollout_percent:
        raise RolloutError('el local ya está en el %d %%: para bajar usa rollback --stage %d'
                           % (settings.rollout_percent, settings.rollout_percent))
    ranking = frequency_ranking(local_id, now)
    result = RolloutResult('advance', local_id, channel, dry_run, universe=len(ranking),
                           target=target_size(len(ranking), percent))
    top = [s.client_id for s in ranking[:result.target]]
    result.added = _enroll(top, channel, stage_source(percent), now)
    result.already = len(top) - result.added
    settings.rollout_mode, settings.rollout_percent, settings.datetime_updated = 'percent', percent, now
    result.rollout_mode, result.rollout_percent = 'percent', percent
    _commit(dry_run)
    return result


def rollback(local_id: str, stage: int, channel: str = rc.CHANNEL_EMAIL, dry_run: bool = False,
             now: Optional[datetime.datetime] = None) -> RolloutResult:
    """Retrocede una etapa: da de baja solo las inscripciones de `percent-<stage>` y baja el porcentaje a la etapa anterior (0 si es la 1.ª).

    Las inscripciones a mano y las de las demás etapas se conservan, y los recordatorios ya creados no se tocan. Solo se mueve el
    porcentaje si el local está en modo `percent` y en esa etapa.
    """
    _check_channel(channel)
    _check_stage(stage)
    settings = _settings(local_id)
    now = _now(now)
    result = RolloutResult('rollback', local_id, channel, dry_run)
    result.removed = (ReminderEnrollmentModel.query
                      .filter(ReminderEnrollmentModel.channel == channel, ReminderEnrollmentModel.source == stage_source(stage),
                              ReminderEnrollmentModel.client_id.in_(db.session.query(ClientModel.id)
                                                                    .filter(ClientModel.local_id == local_id)))
                      .delete(synchronize_session=False))
    if settings.rollout_mode == 'percent' and settings.rollout_percent == stage:
        previous = STAGES[STAGES.index(stage) - 1] if STAGES.index(stage) > 0 else 0
        settings.rollout_percent, settings.datetime_updated = previous, now
    result.rollout_mode, result.rollout_percent = settings.rollout_mode, settings.rollout_percent
    _commit(dry_run)
    return result


def set_mode(local_id: str, mode: str, dry_run: bool = False, now: Optional[datetime.datetime] = None) -> RolloutResult:
    """Cambia el modo del local (`allowlist`, `percent` o `all`). `all` no exige inscripción; no borra ni crea inscripciones."""
    if mode not in rc.ROLLOUT_MODES:
        raise RolloutError('modo desconocido: %r (usa %s)' % (mode, ', '.join(rc.ROLLOUT_MODES)))
    settings = _settings(local_id)
    settings.rollout_mode, settings.datetime_updated = mode, _now(now)
    result = RolloutResult('mode', local_id, '-', dry_run, rollout_mode=mode, rollout_percent=settings.rollout_percent)
    _commit(dry_run)
    return result
