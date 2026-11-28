from db import db

# Ciclo de vida de una fila: pending -> sending -> sent; ramas failed (reintentable), skipped (no se enviará) y
# abandoned (agotado el tiempo útil o los intentos).
REMINDER_PENDING = 'pending'
REMINDER_SENDING = 'sending'
REMINDER_SENT = 'sent'
REMINDER_FAILED = 'failed'
REMINDER_SKIPPED = 'skipped'
REMINDER_ABANDONED = 'abandoned'
REMINDER_STATUSES = (REMINDER_PENDING, REMINDER_SENDING, REMINDER_SENT, REMINDER_FAILED, REMINDER_SKIPPED,
                     REMINDER_ABANDONED)


class ReminderModel(db.Model):
    """Un recordatorio por reserva y hora de cita, sea cual sea el canal (la BD es la fuente de verdad).

    La UNIQUE (booking_id, appointment_start) es la garantía de idempotencia: el canal es una columna mutable mientras
    la fila no esté `sent`. No guarda el token ni el email del cliente.
    """
    __tablename__ = 'reminder'
    __table_args__ = (
        db.UniqueConstraint('booking_id', 'appointment_start', name='uq_reminder_booking_start'),
        db.Index('ix_reminder_status_next_attempt', 'status', 'next_attempt_at'),
        db.Index('ix_reminder_local_status', 'local_id', 'status'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), nullable=False)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='SET NULL'), nullable=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    channel = db.Column(db.String(10), nullable=False)
    appointment_start = db.Column(db.DateTime, nullable=False)  # datetime_init de la reserva cuando se creó la fila
    status = db.Column(db.String(10), nullable=False, default=REMINDER_PENDING, server_default=REMINDER_PENDING)
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    message_id = db.Column(db.String(255), nullable=True)
    skip_reason = db.Column(db.String(20), nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
