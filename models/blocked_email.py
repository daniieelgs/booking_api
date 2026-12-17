from db import db


class BlockedEmailModel(db.Model):
    """Email que no quiere recibir recordatorios en un local. Solo afecta al canal email (no al teléfono).

    `source`: `unsubscribe` = el propio cliente pulsó el enlace de baja del correo; `staff` = lo bloqueó el salón a mano
    (p. ej. el cliente lo pidió en persona o por teléfono). El momento del bloqueo es `datetime_created`.
    """
    __tablename__ = 'blocked_email'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'email_norm', name='uq_blocked_email_local_email'),
        db.CheckConstraint("source IN ('unsubscribe', 'staff')", name='ck_blocked_email_source'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    email_norm = db.Column(db.String(100), nullable=False)  # minúsculas y sin espacios; o `hmac:<64 hex>` si se suprimió a su titular (#224, `helpers/PrivacyKeys.py`)
    source = db.Column(db.String(12), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
