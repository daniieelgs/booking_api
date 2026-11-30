from db import db

# Canales de envío. Catálogo (no un CHECK): añadir WhatsApp u otro canal es un INSERT, no un ALTER sobre una BD que
# comparten dos servidores. La clave es el propio código, así las consultas no necesitan JOIN y el dato es legible.
CHANNEL_EMAIL = 'email'
CHANNEL_WHATSAPP = 'whatsapp'
REMINDER_CHANNELS = {
    CHANNEL_EMAIL: 'Correo electrónico',
    CHANNEL_WHATSAPP: 'WhatsApp',
}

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
REMINDER_STATUS_DESCRIPTIONS = {
    REMINDER_PENDING: 'Espera su hora de envío o un reintento',
    REMINDER_SENDING: 'Un worker lo ha reclamado y lo está enviando',
    REMINDER_SENT: 'Enviado',
    REMINDER_CANCELLED: 'No enviado: la reserva ya no está confirmada',
    REMINDER_MOVED: 'No enviado: la cita cambió de hora',
    REMINDER_OPTED_OUT: 'No enviado: el cliente rechazó los recordatorios',
    REMINDER_BLOCKED: 'No enviado: el destino del canal está bloqueado',
    REMINDER_NO_CONTACT: 'No enviado: sin destino válido para el canal',
    REMINDER_TOO_LATE: 'No enviado: faltaba menos del mínimo para la cita',
    REMINDER_ABANDONED: 'No enviado: agotados los intentos',
}
REMINDER_STATUSES = tuple(REMINDER_STATUS_DESCRIPTIONS)


class ReminderChannelModel(db.Model):
    """Catálogo de canales de recordatorio (`email`, `whatsapp`)."""
    __tablename__ = 'reminder_channel'

    code = db.Column(db.String(10), primary_key=True)
    description = db.Column(db.String(60), nullable=False)


class ReminderStatusModel(db.Model):
    """Catálogo de estados de un recordatorio (ver `REMINDER_STATUS_DESCRIPTIONS`)."""
    __tablename__ = 'reminder_status'

    code = db.Column(db.String(10), primary_key=True)
    description = db.Column(db.String(60), nullable=False)
