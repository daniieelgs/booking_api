from db import db


class BlockedPhoneModel(db.Model):
    """Teléfono que no quiere recibir recordatorios en un local. Solo afecta al canal WhatsApp (no al email).

    `source`: `stop` = el propio cliente respondió "BAJA" por WhatsApp; `staff` = lo bloqueó el salón a mano. El momento
    del bloqueo es `datetime_created`.
    """
    __tablename__ = 'blocked_phone'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'phone_norm', name='uq_blocked_phone_local_phone'),
        db.CheckConstraint("source IN ('stop', 'staff')", name='ck_blocked_phone_source'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    phone_norm = db.Column(db.String(80), nullable=False)  # E.164 sin espacios ni '+'; o `hmac:<64 hex>` si se suprimió a su titular (#224, `helpers/PrivacyKeys.py`)
    source = db.Column(db.String(12), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
