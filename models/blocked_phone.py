from db import db


class BlockedPhoneModel(db.Model):
    """Teléfono que no quiere recibir recordatorios en un local. Solo afecta al canal WhatsApp (no al email)."""
    __tablename__ = 'blocked_phone'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'phone_norm', name='uq_blocked_phone_local_phone'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    phone_norm = db.Column(db.String(20), nullable=False)  # E.164 sin espacios ni '+'
    source = db.Column(db.String(20), nullable=False)  # whatsapp-stop / staff
    blocked_at = db.Column(db.DateTime, nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
