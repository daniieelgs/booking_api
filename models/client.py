from db import db


class ClientModel(db.Model):
    """Cliente de un local, reconocido por su teléfono normalizado (no hay cuentas de usuario).

    Guarda solo el teléfono y las preferencias de recordatorio; el email y el nombre se leen de la reserva en cada
    envío. Los bloqueos (bajas) no viven aquí: ver `BlockedEmailModel` y `BlockedPhoneModel`.
    """
    __tablename__ = 'client'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'phone_norm', name='uq_client_local_phone'),
        db.Index('ix_client_local_last_booking', 'local_id', 'last_booking_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    phone_norm = db.Column(db.String(20), nullable=False)  # E.164 sin espacios ni '+', p. ej. 34600000000
    reminder_opt_in = db.Column(db.Boolean, nullable=True)  # NULL = sin respuesta
    reminder_opt_in_at = db.Column(db.DateTime, nullable=True)
    reminder_opt_in_source = db.Column(db.String(20), nullable=True)  # form/api-default/backfill/staff/whatsapp-stop
    reminder_opt_in_text_version = db.Column(db.String(20), nullable=True)
    bookings_12m = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    active_months_12m = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    last_booking_at = db.Column(db.DateTime, nullable=True)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
