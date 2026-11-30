"""Idempotencia y claim de las filas `reminder` (F1.6): la BD, no Redis, es la fuente de verdad de la entrega.

Un recordatorio es una fila por (reserva, hora de cita), sea cual sea el canal. Todas las transiciones son `UPDATE`
condicionales y atómicos sobre una sola fila (`WHERE id = ... AND status = ...`), así que son seguras con varios barridos y workers
a la vez y con los dos servidores sobre la misma MariaDB: InnoDB serializa los `UPDATE` de una fila y el que llega segundo
reevalúa el `WHERE`, no encuentra la fila en el estado esperado y devuelve `rowcount` 0. Ningún camino usa "leer y luego escribir".

Ciclo de vida (los estados están en `models/reminder_catalog.py`):

    create_reminder ─► pending ──claim──► sending ──mark_sent──► sent            (definitivo, nunca se reenvía)
                          ▲                  │ ├─mark_failed──► pending (espera lineal) | abandoned (sin intentos)
                          │                  │ └─mark_skipped─► cancelled | moved | opted_out | blocked | no_contact | too_late
                          └─ recover_expired_claims ◄──────────┘   (el worker murió: venció la caducidad del claim)

- `next_attempt_at` es un instante UTC naive. En `pending` es "no antes de"; en `sending` es la caducidad del claim.
- El claim devuelve el **número de intento** (el valor de `attempts` tras reclamar). Las transiciones posteriores lo exigen: si el
  claim caducó y otro worker reclamó la fila, el worker original ya no puede cerrarla (devuelve `False`).
- Reintento con espera **lineal**: `REMINDER_RETRY_MINUTES × nº de intento`. Agotado `REMINDER_MAX_ATTEMPTS` la fila pasa a `abandoned`.
- Sin reintentos de Celery (`max_retries=0`): reintenta el barrido, que vuelve a encontrar la fila `pending`.
- Este módulo no envía nada ni decide qué reservas son elegibles: lo hacen la tarea de envío (F1.7) y el barrido (F1.8).

Todas las funciones aceptan `now` (instante UTC naive) para poder probarlas; por defecto es el UTC actual.
"""
import datetime
from typing import Optional

from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import commit, db, rollback
from models.reminder import ReminderModel
from models.reminder_catalog import (REMINDER_ABANDONED, REMINDER_PENDING, REMINDER_SENDING, REMINDER_SENT,
                                     REMINDER_TERMINAL_SKIPPED)


def _now(now):
    return now if now is not None else datetime.datetime.utcnow()


def _update(query, values) -> int:
    """Ejecuta un `UPDATE` condicional y confirma; devuelve las filas afectadas. Revierte si falla."""
    try:
        count = query.update(values, synchronize_session=False)
        commit()
        return count
    except Exception:
        rollback()
        raise


def retry_delay(attempt: int) -> datetime.timedelta:
    """Espera lineal antes del siguiente intento: `REMINDER_RETRY_MINUTES × nº de intento` (15, 30, 45... min)."""
    return datetime.timedelta(minutes=max(1, int(app_globals.REMINDER_RETRY_MINUTES)) * max(1, attempt))


def claim_ttl() -> datetime.timedelta:
    return datetime.timedelta(seconds=max(1, int(app_globals.REMINDER_CLAIM_TTL)))


def max_attempts() -> int:
    return max(1, int(app_globals.REMINDER_MAX_ATTEMPTS))


# --------------------------------------------------------------------------------------------------------------------
# Crear
# --------------------------------------------------------------------------------------------------------------------

def create_reminder(booking_id: int, appointment_start: datetime.datetime, channel: str,
                    next_attempt_at: datetime.datetime, now=None) -> Optional[ReminderModel]:
    """Inserta el recordatorio de una reserva y hora de cita. Devuelve la fila, o `None` si ya existía.

    La restricción `UNIQUE (booking_id, appointment_start)` es la garantía: dos barridos que insertan a la vez, o repetir el
    barrido, dejan una sola fila. Otra hora de cita de la misma reserva sí crea una fila nueva.
    """
    now = _now(now)
    reminder = ReminderModel(booking_id=booking_id, appointment_start=appointment_start, channel=channel,
                             status=REMINDER_PENDING, attempts=0, next_attempt_at=next_attempt_at,
                             datetime_created=now, datetime_updated=now)
    try:
        db.session.add(reminder)
        commit()
        return reminder
    except IntegrityError:
        rollback()
        existing = ReminderModel.query.filter_by(booking_id=booking_id, appointment_start=appointment_start).first()
        if existing is None:  # no era la UNIQUE (p. ej. canal inexistente): no se oculta
            raise
        return None


# --------------------------------------------------------------------------------------------------------------------
# Claim
# --------------------------------------------------------------------------------------------------------------------

def claim(reminder_id: int, channel: Optional[str] = None, now=None) -> Optional[int]:
    """Reclama el recordatorio para enviarlo. Devuelve el número de intento si ganó, o `None` si no.

    Solo gana quien consigue pasar la fila de `pending` a `sending` (y solo si ya le toca: `next_attempt_at <= now`); los demás,
    y cualquier fila `sent`, terminal o ya reclamada, obtienen `None`. Con `channel` se actualiza el canal en el mismo
    `UPDATE` (cambio de canal en caliente): como solo afecta a filas `pending`, una fila `sent` nunca cambia de canal.
    La fila queda reclamada hasta `now + REMINDER_CLAIM_TTL`; pasado ese instante se considera abandonada por un worker muerto.
    """
    now = _now(now)
    values = {'status': REMINDER_SENDING, 'attempts': ReminderModel.attempts + 1,
              'next_attempt_at': now + claim_ttl(), 'datetime_updated': now}
    if channel is not None:
        values['channel'] = channel
    try:
        won = ReminderModel.query.filter(ReminderModel.id == reminder_id, ReminderModel.status == REMINDER_PENDING,
                                         ReminderModel.next_attempt_at <= now).update(values, synchronize_session=False)
        attempt = None
        if won == 1:
            attempt = db.session.query(ReminderModel.attempts).filter(ReminderModel.id == reminder_id).scalar()
        commit()
        return attempt
    except Exception:
        rollback()
        raise


def set_channel(reminder_id: int, channel: str, now=None) -> bool:
    """Cambia el canal de una fila que aún está `pending`. Nunca toca una `sending`, `sent` ni terminal."""
    now = _now(now)
    return _update(ReminderModel.query.filter(ReminderModel.id == reminder_id, ReminderModel.status == REMINDER_PENDING),
                   {'channel': channel, 'datetime_updated': now}) == 1


# --------------------------------------------------------------------------------------------------------------------
# Cerrar un intento (el worker que reclamó pasa su `attempt`)
# --------------------------------------------------------------------------------------------------------------------

def _owned(reminder_id: int, attempt: int):
    """La fila, solo si sigue reclamada por ESE intento (si caducó y la reclamó otro, `attempts` ya es otro)."""
    return ReminderModel.query.filter(ReminderModel.id == reminder_id, ReminderModel.status == REMINDER_SENDING,
                                      ReminderModel.attempts == attempt)


def mark_sent(reminder_id: int, attempt: int, now=None) -> bool:
    """Envío correcto: estado `sent` (definitivo). El momento del envío queda en `datetime_updated`."""
    return _update(_owned(reminder_id, attempt), {'status': REMINDER_SENT, 'datetime_updated': _now(now)}) == 1


def mark_failed(reminder_id: int, attempt: int, now=None) -> Optional[str]:
    """Envío fallido. Devuelve el estado resultante o `None` si este intento ya no era el dueño de la fila.

    Con intentos restantes la fila vuelve a `pending` con espera lineal (`retry_delay(attempt)`); agotados
    `REMINDER_MAX_ATTEMPTS`, pasa a `abandoned`. El motivo del fallo va al log, no a la BD.
    """
    now = _now(now)
    if attempt >= max_attempts():
        status, values = REMINDER_ABANDONED, {'status': REMINDER_ABANDONED, 'datetime_updated': now}
    else:
        status = REMINDER_PENDING
        values = {'status': REMINDER_PENDING, 'next_attempt_at': now + retry_delay(attempt), 'datetime_updated': now}
    return status if _update(_owned(reminder_id, attempt), values) == 1 else None


def mark_skipped(reminder_id: int, attempt: int, reason: str, now=None) -> bool:
    """El envío ya no procede (revalidación justo antes de enviar): estado terminal con su motivo."""
    if reason not in REMINDER_TERMINAL_SKIPPED:
        raise ValueError('motivo de omisión desconocido: %r' % (reason,))
    return _update(_owned(reminder_id, attempt), {'status': reason, 'datetime_updated': _now(now)}) == 1


# --------------------------------------------------------------------------------------------------------------------
# Mantenimiento (lo llama el barrido)
# --------------------------------------------------------------------------------------------------------------------

def skip_pending(booking_id: int, reason: str, keep_start: Optional[datetime.datetime] = None, now=None) -> int:
    """Pasa a terminal las filas `pending` de una reserva (no las que ya se están enviando ni las `sent`).

    - Cambio de hora de la cita: `skip_pending(booking_id, 'moved', keep_start=<hora nueva>)` retira la fila de la hora antigua; la
      hora nueva tendrá su propio recordatorio.
    - Reserva cancelada: `skip_pending(booking_id, 'cancelled')`.
    Devuelve cuántas filas cambió.
    """
    if reason not in REMINDER_TERMINAL_SKIPPED:
        raise ValueError('motivo de omisión desconocido: %r' % (reason,))
    query = ReminderModel.query.filter(ReminderModel.booking_id == booking_id, ReminderModel.status == REMINDER_PENDING)
    if keep_start is not None:
        query = query.filter(ReminderModel.appointment_start != keep_start)
    return _update(query, {'status': reason, 'datetime_updated': _now(now)})


def recover_expired_claims(now=None, limit: int = 200) -> int:
    """Rescata las filas `sending` cuyo claim venció (el worker murió o se colgó). Devuelve cuántas.

    Cada una se trata como un intento fallido: vuelve a `pending` con la espera lineal de su intento, o a `abandoned` si ya
    gastó `REMINDER_MAX_ATTEMPTS`. Usa el mismo cierre guardado por intento, así que si el worker original termina justo
    ahora, uno de los dos gana y el otro no cambia nada.
    """
    now = _now(now)
    expired = (db.session.query(ReminderModel.id, ReminderModel.attempts)
               .filter(ReminderModel.status == REMINDER_SENDING, ReminderModel.next_attempt_at <= now)
               .order_by(ReminderModel.next_attempt_at).limit(limit).all())
    recovered = 0
    for reminder_id, attempt in expired:
        if mark_failed(reminder_id, attempt, now=now) is not None:
            recovered += 1
    return recovered
