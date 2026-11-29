"""Configuración de los recordatorios en dos niveles (F1.5).

- **Sistema**: `globals.py` + entorno. `REMINDER_ENABLED` es el interruptor general: apagado, nada de lo de aquí toca la BD.
- **Local**: tablas `local_reminder_settings`, `local_reminder_quiet_hours` y `local_reminder_activation`, que edita el
  dueño a mano (sin endpoint). Sin fila de ajustes = recordatorios apagados para ese local.

Los ajustes se cargan **juntos, de una vez** (unas pocas consultas, no una por local) en una instantánea en memoria con TTL
(`REMINDER_SETTINGS_CACHE_SECONDS`). Se cachea solo configuración (ajustes validados y los `worker_id` de cada local activo):
nunca reservas, consentimientos ni filas `reminder`, que siempre se leen de la BD. Un cambio del dueño se aplica en cuanto
caduca la instantánea de ese proceso.

Un ajuste inválido deja ese local apagado y se registra **una vez por carga** (es decir, una vez por TTL), sin tocar su marca de
activación. La marca de activación (`local_reminder_activation`) la gestiona el sistema al cargar: se estampa la primera vez que
se ve el local activado y se borra cuando se ve apagado, de modo que activar un local no provoca una ráfaga de recordatorios
atrasados (solo se envían los que vencen desde el instante de activación). Apagar y volver a encender un local solo reinicia la
marca si se observa apagado al menos una carga; el runbook recomienda esperar más que el TTL entre ambas cosas.

Con el sistema apagado no se lee ni se escribe nada: ni ajustes ni marcas.
"""
import dataclasses
import threading
import time
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import addAndCommit, db, deleteAndCommit, rollback
from helpers import ReminderController as rc
from helpers.ReminderController import ReminderSettings
from models.local import LocalModel
from models.local_reminder_settings import (LocalReminderActivationModel, LocalReminderQuietHoursModel,
                                            LocalReminderSettingsModel)
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel

_clock = time.monotonic  # sustituible en los tests
_lock = threading.RLock()
_snapshot = None


@dataclass(frozen=True)
class ConfigSnapshot:
    """Ajustes validados de los locales que tienen fila, y los `worker_id` de los locales activados."""
    settings: Mapping[str, ReminderSettings]
    workers: Mapping[str, Tuple[int, ...]]
    loaded_at: float


def system_enabled() -> bool:
    """Interruptor general del servidor. Se lee en cada llamada, para poder cambiarlo en los tests."""
    return bool(app_globals.REMINDER_ENABLED)


def cache_ttl_seconds() -> int:
    return max(0, int(app_globals.REMINDER_SETTINGS_CACHE_SECONDS))


def invalidate_cache() -> None:
    global _snapshot
    with _lock:
        _snapshot = None


# --------------------------------------------------------------------------------------------------------------------
# Carga
# --------------------------------------------------------------------------------------------------------------------

def _stamp_activation(local_id) -> LocalReminderActivationModel:
    """Marca el instante (UTC) en que se ve el local activado por primera vez. Tolera la carrera con otro proceso."""
    try:
        activation = LocalReminderActivationModel(local_id=local_id)
        addAndCommit(activation)
        return activation
    except IntegrityError:
        return LocalReminderActivationModel.query.filter_by(local_id=local_id).one()


def _load() -> ConfigSnapshot:
    rows = (db.session.query(LocalReminderSettingsModel, LocalModel.location)
            .join(LocalModel, LocalModel.id == LocalReminderSettingsModel.local_id).all())
    quiet = {q.local_id: q for q in LocalReminderQuietHoursModel.query.all()}
    activations = {a.local_id: a for a in LocalReminderActivationModel.query.all()}

    settings: Dict[str, ReminderSettings] = {}
    for row, location in rows:
        raw = {'location': location, 'enabled': row.enabled, 'channel': row.channel, 'rollout_mode': row.rollout_mode,
               'rollout_percent': row.rollout_percent, 'hours_before': row.hours_before,
               'min_minutes': row.min_minutes, 'consent_text': row.consent_text,
               'unsubscribe_link': row.unsubscribe_link}
        window = quiet.get(row.local_id)
        if window is not None:
            raw.update(quiet_start=window.quiet_start, quiet_end=window.quiet_end)
        activation = activations.get(row.local_id)
        if activation is not None:
            raw['activated_at'] = activation.datetime_created

        validated, errors = rc.validate_settings(raw)
        if validated is None:
            app_globals.log(f"Invalid reminder settings for local '{row.local_id}'; the local is treated as off: "
                            f"{'; '.join(errors)}", level='ERROR')
            continue  # sin tocar la marca de activación: un error de edición no debe reiniciarla

        if validated.enabled and activation is None:
            activation = _stamp_activation(row.local_id)
            validated = dataclasses.replace(validated, activated_at=activation.datetime_created)
        elif not validated.enabled and activation is not None:
            deleteAndCommit(activation)
            validated = dataclasses.replace(validated, activated_at=None)
        activations.pop(row.local_id, None)
        settings[row.local_id] = validated

    with_row = {row.local_id for row, _ in rows}
    for orphan in activations.values():  # activaciones de locales sin fila de ajustes (las de filas inválidas se respetan)
        if orphan.local_id not in with_row:
            deleteAndCommit(orphan)

    active_ids = [local_id for local_id, s in settings.items() if s.enabled]
    workers: Dict[str, list] = {local_id: [] for local_id in active_ids}
    if active_ids:
        for local_id, worker_id in (db.session.query(WorkGroupModel.local_id, WorkGroupWorkerModel.worker_id)
                                    .join(WorkGroupWorkerModel, WorkGroupWorkerModel.work_group_id == WorkGroupModel.id)
                                    .filter(WorkGroupModel.local_id.in_(active_ids))
                                    .distinct().order_by(WorkGroupModel.local_id, WorkGroupWorkerModel.worker_id)):
            workers[local_id].append(worker_id)
    return ConfigSnapshot(settings=settings, workers={k: tuple(v) for k, v in workers.items()}, loaded_at=_clock())


def get_snapshot() -> Optional[ConfigSnapshot]:
    """La instantánea vigente (recargada si caducó), o `None` con el sistema apagado (sin tocar la BD).

    Si la recarga falla se sigue sirviendo la anterior; sin anterior, una instantánea vacía (no se envía nada). En ambos casos
    se reintenta tras el TTL, no en cada llamada.
    """
    global _snapshot
    if not system_enabled():
        return None
    with _lock:
        current = _snapshot
        if current is not None and _clock() - current.loaded_at < cache_ttl_seconds():
            return current
        try:
            _snapshot = _load()
        except Exception as e:
            rollback()
            app_globals.log('Could not load the reminder settings.', level='ERROR', error=e)
            _snapshot = dataclasses.replace(current, loaded_at=_clock()) if current is not None \
                else ConfigSnapshot(settings={}, workers={}, loaded_at=_clock())
        return _snapshot


# --------------------------------------------------------------------------------------------------------------------
# Consulta
# --------------------------------------------------------------------------------------------------------------------

def get_local_settings(local_id) -> Optional[ReminderSettings]:
    """Ajustes validados del local, o `None` si el sistema está apagado, no tiene fila o su fila es inválida."""
    snapshot = get_snapshot()
    return snapshot.settings.get(local_id) if snapshot else None


def active_locals() -> Dict[str, ReminderSettings]:
    """{local_id: ajustes} de los locales con recordatorios activados y ajustes válidos (vacío con el sistema apagado)."""
    snapshot = get_snapshot()
    return {local_id: s for local_id, s in snapshot.settings.items() if s.enabled} if snapshot else {}


def local_worker_ids(local_id) -> Tuple[int, ...]:
    """`worker_id` de los workers de un local activado (vacío si no lo está)."""
    snapshot = get_snapshot()
    return snapshot.workers.get(local_id, ()) if snapshot else ()
