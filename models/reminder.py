from db import db

# Estado de un recordatorio. `pending` (espera su hora o un reintento), `sending` (un worker lo reclamó) y `sent` son
# los estados vivos; el resto son terminales y dicen por qué no se enviará (sin columna `skip_reason` con NULL).
REMINDER_PENDING = 'pending'
REMINDER_SENDING = 'sending'
REMINDER_SENT = 'sent'
REMINDER_CANCELLED = 'cancelled'  # la reserva ya no está confirmada
REMINDER_MOVED = 'moved'  # la cita cambió de hora
REMINDER_OPTED_OUT = 'opted_out'  # el cliente rechazó los recordatorios
REMINDER_BLOCKED = 'blocked'  # el destino del canal está bloqueado
REMINDER_NO_CONTACT = 'no_contact'  # sin destino válido para el canal
REMINDER_TOO_LATE = 'too_late'  # faltan menos del mínimo de minutos
REMINDER_ABANDONED = 'abandoned'  # agotados los intentos
REMINDER_TERMINAL_SKIPPED = (REMINDER_CANCELLED, REMINDER_MOVED, REMINDER_OPTED_OUT, REMINDER_BLOCKED,
                             REMINDER_NO_CONTACT, REMINDER_TOO_LATE, REMINDER_ABANDONED)
REMINDER_STATUSES = (REMINDER_PENDING, REMINDER_SENDING, REMINDER_SENT) + REMINDER_TERMINAL_SKIPPED


def _in(column, values):
    return "%s IN (%s)" % (column, ', '.join("'%s'" % v for v in values))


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
        db.CheckConstraint(_in('status', REMINDER_STATUSES), name='ck_reminder_status'),
        db.CheckConstraint("channel IN ('email', 'whatsapp')", name='ck_reminder_channel'),
        db.CheckConstraint('attempts >= 0', name='ck_reminder_attempts'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), nullable=False)
    appointment_start = db.Column(db.DateTime, nullable=False)  # datetime_init de la reserva cuando se creó la fila
    channel = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(10), nullable=False, default=REMINDER_PENDING, server_default=REMINDER_PENDING)
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    # Instante absoluto en UTC (no hora local): `pending` = no antes de esta hora; `sending` = caducidad del claim.
    next_attempt_at = db.Column(db.DateTime, nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
