from db import db

from models.reminder_catalog import (  # noqa: F401  (se reexportan: es la API pública del módulo)
    REMINDER_ABANDONED, REMINDER_BLOCKED, REMINDER_CANCELLED, REMINDER_MOVED, REMINDER_NO_CONTACT, REMINDER_OPTED_OUT,
    REMINDER_PENDING, REMINDER_SENDING, REMINDER_SENT, REMINDER_STATUSES, REMINDER_TERMINAL_SKIPPED, REMINDER_TOO_LATE)


class ReminderModel(db.Model):
    """Un recordatorio por reserva y hora de cita, sea cual sea el canal (la BD es la fuente de verdad).

    La UNIQUE (booking_id, appointment_start) es la garantía de idempotencia: el canal es una columna mutable mientras
    la fila no esté `sent`. No guarda nada derivable: el local y el cliente salen de la reserva, el momento del envío
    es `datetime_updated` de la fila `sent` y los errores van al log estructurado (no a la BD). Sin columnas NULL.
    """
    __tablename__ = 'reminder'
    __table_args__ = (
        db.UniqueConstraint('booking_id', 'appointment_start', name='uq_reminder_booking_start'),
        db.Index('ix_reminder_status_next_attempt', 'status', 'next_attempt_at'),
        db.CheckConstraint('attempts >= 0', name='ck_reminder_attempts'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), nullable=False)
    appointment_start = db.Column(db.DateTime, nullable=False)  # datetime_init de la reserva cuando se creó la fila
    channel = db.Column(db.String(10), db.ForeignKey('reminder_channel.code'), nullable=False)
    status = db.Column(db.String(10), db.ForeignKey('reminder_status.code'), nullable=False, default=REMINDER_PENDING, server_default=REMINDER_PENDING)
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    # Instante absoluto en UTC (no hora local): `pending` = no antes de esta hora; `sending` = caducidad del claim.
    next_attempt_at = db.Column(db.DateTime, nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
