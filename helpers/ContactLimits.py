"""Tope de reservas activas por teléfono y por correo en la reserva pública (#204): que una misma persona no ocupe muchos huecos de la agenda.

Es una regla de negocio, no un límite de ritmo: cuenta las reservas **pendientes o confirmadas que aún no han terminado** del mismo local cuyo teléfono (normalizado,
la misma identidad `client` que usan los recordatorios) o correo (sin distinguir mayúsculas) coincidan con los de la nueva. `BOOKING_MAX_ACTIVE_PER_CONTACT` (0 = apagado).
Solo se aplica a la reserva pública: el personal del local puede reservar a un mismo cliente cuantas veces haga falta. Es un tope blando: dos peticiones simultáneas
del mismo contacto pueden pasarse por una; el solape de un mismo peluquero sigue protegido por el lock y la BD.
"""
from typing import Optional

from sqlalchemy import func, select

import globals as g
from globals import CONFIRMED_STATUS, PENDING_STATUS
from helpers.DatetimeHelper import now
from helpers.PhoneHelper import normalize_phone
from models.booking import BookingModel
from models.client import ClientModel
from models.status import StatusModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel


def active_bookings_of_contact(local, email: Optional[str], phone: Optional[str]) -> int:
    """Reservas activas (`C`/`P`, sin terminar) del local con ese correo o ese teléfono."""
    status_ids = [row[0] for row in StatusModel.query.with_entities(StatusModel.id).filter(StatusModel.status.in_((CONFIRMED_STATUS, PENDING_STATUS))).all()]
    local_now = now(local.location).replace(tzinfo=None)  # las fechas de la BD son hora de reloj del local
    workers = select(WorkGroupWorkerModel.worker_id).join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id).where(WorkGroupModel.local_id == local.id)
    base = BookingModel.query.filter(BookingModel.status_id.in_(status_ids), BookingModel.datetime_end >= local_now, BookingModel.worker_id.in_(workers))
    ids = set()
    if email and email.strip():
        ids.update(row[0] for row in base.with_entities(BookingModel.id).filter(func.lower(BookingModel.client_email) == email.strip().lower()).all())
    normalized = normalize_phone(phone)
    if normalized:
        client = ClientModel.query.filter_by(local_id=local.id, phone_norm=normalized).first()
        if client is not None:
            ids.update(row[0] for row in base.with_entities(BookingModel.id).filter(BookingModel.client_id == client.id).all())
    return len(ids)


def too_many_active(local, email: Optional[str], phone: Optional[str]) -> bool:
    cap = g.BOOKING_MAX_ACTIVE_PER_CONTACT
    return cap > 0 and active_bookings_of_contact(local, email, phone) >= cap
