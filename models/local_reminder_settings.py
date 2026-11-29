from db import db

DEFAULT_CONSENT_TEXT = 'Quiero recibir recordatorios de mi cita.'


class LocalReminderSettingsModel(db.Model):
    """Ajustes de recordatorio de un local, que el dueño edita a mano en la BD. Sin fila = recordatorios apagados.

    Va aparte de `local_settings` para no mezclar una función con la configuración general del local, y para no tocar
    esa tabla. Todas las columnas son NOT NULL con un defecto seguro. Las dos partes opcionales viven en tablas
    propias para evitar NULL: la franja de silencio (`LocalReminderQuietHoursModel`) y la marca de activación que
    pone el sistema (`LocalReminderActivationModel`).
    """
    __tablename__ = 'local_reminder_settings'
    __table_args__ = (
        db.UniqueConstraint('local_id', name='uq_local_reminder_settings_local'),
        db.CheckConstraint("rollout_mode IN ('allowlist', 'percent', 'all')", name='ck_local_reminder_rollout_mode'),
        db.CheckConstraint('rollout_percent BETWEEN 0 AND 100', name='ck_local_reminder_rollout_percent'),
        db.CheckConstraint('hours_before > 0', name='ck_local_reminder_hours_before'),
        db.CheckConstraint('min_minutes >= 0', name='ck_local_reminder_min_minutes'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    channel = db.Column(db.String(10), db.ForeignKey('reminder_channel.code'), nullable=False, default='email',
                        server_default='email')
    rollout_mode = db.Column(db.String(10), nullable=False, default='allowlist', server_default='allowlist')
    rollout_percent = db.Column(db.Integer, nullable=False, default=0, server_default='0')  # solo en modo `percent`
    hours_before = db.Column(db.Integer, nullable=False, default=24, server_default='24')
    min_minutes = db.Column(db.Integer, nullable=False, default=60, server_default='60')
    # Texto de la casilla de consentimiento: se envía al frontend y se copia en `reminder_consent` al crear la reserva.
    consent_text = db.Column(db.String(255), nullable=False, default=DEFAULT_CONSENT_TEXT,
                             server_default=DEFAULT_CONSENT_TEXT)
    # Enlace de baja del email (con `{booking_token}`); vacío = el correo sale sin enlace de baja. El dueño lo edita a mano.
    unsubscribe_link = db.Column(db.String(255), nullable=True)  # NULL = el correo sale sin enlace de baja (como cancel_link)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)


class LocalReminderQuietHoursModel(db.Model):
    """Franja de silencio de un local (no se envía dentro de ella). Sin fila = sin franja. Puede cruzar medianoche."""
    __tablename__ = 'local_reminder_quiet_hours'
    __table_args__ = (
        db.UniqueConstraint('local_id', name='uq_local_reminder_quiet_hours_local'),
        db.CheckConstraint('quiet_start <> quiet_end', name='ck_local_reminder_quiet_hours'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    quiet_start = db.Column(db.Time, nullable=False)  # inclusive; p. ej. 21:00
    quiet_end = db.Column(db.Time, nullable=False)  # exclusivo; p. ej. 08:00
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)


class LocalReminderActivationModel(db.Model):
    """Marca de activación que gestiona el sistema, no el dueño: existe mientras el local está activado.

    El barrido la inserta la primera vez que ve el local con `enabled` y la borra al apagarlo. El instante de
    activación es `datetime_created` (UTC): solo se envían los recordatorios cuyo envío vence en o después de él, así
    que activar un local nunca provoca una ráfaga de recordatorios atrasados.
    """
    __tablename__ = 'local_reminder_activation'
    __table_args__ = (
        db.UniqueConstraint('local_id', name='uq_local_reminder_activation_local'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
