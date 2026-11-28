from db import db

class LocalSettingsModel(db.Model):
    __tablename__ = "local_settings"
    
    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    domain = db.Column(db.String(100), unique=False, nullable=True)
    website = db.Column(db.String(300), unique=False, nullable=True)
    instagram = db.Column(db.String(100), unique=False, nullable=True)
    facebook = db.Column(db.String(100), unique=False, nullable=True)
    twitter = db.Column(db.String(100), unique=False, nullable=True)
    whatsapp = db.Column(db.String(100), unique=False, nullable=True)
    linkedin = db.Column(db.String(100), unique=False, nullable=True)
    tiktok = db.Column(db.String(100), unique=False, nullable=True)
    maps = db.Column(db.String(800), unique=False, nullable=True)
    email_contact = db.Column(db.String(70), unique=False, nullable=True)
    phone_contact = db.Column(db.String(13), unique=False, nullable=True)
    email_support = db.Column(db.String(100), unique=False, nullable=True)
    confirmation_link = db.Column(db.String(500), unique=False, nullable=True)
    cancel_link = db.Column(db.String(500), unique=False, nullable=True)
    update_link = db.Column(db.String(500), unique=False, nullable=True) 
    booking_timeout = db.Column(db.Integer, unique=False, nullable=True)
    # Recordatorios: el local nace apagado. Se editan a mano en BD; `reminder_activated_at` lo gestiona el sistema.
    reminder_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    reminder_activated_at = db.Column(db.DateTime, nullable=True)
    reminder_channel = db.Column(db.String(10), nullable=False, default='email', server_default='email')
    reminder_rollout_mode = db.Column(db.String(10), nullable=False, default='allowlist', server_default='allowlist')
    reminder_rollout_percent = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    reminder_hours_before = db.Column(db.Integer, nullable=False, default=24, server_default='24')
    # NULL significa "sin franja" y se pone a mano en la BD: el ORM trata `None` como "usa el DEFAULT de la BD".
    reminder_quiet_start = db.Column(db.Time, nullable=True, server_default='21:00:00')
    reminder_quiet_end = db.Column(db.Time, nullable=True, server_default='08:00:00')
    reminder_min_minutes = db.Column(db.Integer, nullable=False, default=60, server_default='60')
    reminder_buttons = db.Column(db.String(20), nullable=False, default='cancel', server_default='cancel')
    datetime_created = db.Column(db.DateTime, unique=False, nullable=False)
    datetime_updated = db.Column(db.DateTime, unique=False, nullable=False)
    
    local = db.relationship('LocalModel', back_populates='local_settings')
    
    smtp_settings = db.relationship(
        'SmtpSettingsModel', 
        back_populates='local_settings',
        lazy='dynamic',
        cascade="all, delete"
    )
    
    