from db import db


class BlockedEmailModel(db.Model):
    """Email que no quiere recibir recordatorios en un local. Solo afecta al canal email (no al teléfono)."""
    __tablename__ = 'blocked_email'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'email_norm', name='uq_blocked_email_local_email'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    email_norm = db.Column(db.String(100), nullable=False)  # minúsculas y sin espacios
    source = db.Column(db.String(20), nullable=False)  # email-unsubscribe / staff
    blocked_at = db.Column(db.DateTime, nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
