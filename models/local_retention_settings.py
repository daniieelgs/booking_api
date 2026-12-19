from db import db


class LocalRetentionSettingsModel(db.Model):
    """Plazo de conservación propio de un local (#220). Sin fila = el valor por defecto de `RETENTION_BOOKING_MONTHS` (18 meses). El dueño la edita a mano en la
    BD; el código acota el valor al rango `RETENTION_BOOKING_MONTHS_MIN..MAX` (ver `helpers/Purge.py`). `local_retention_settings` solo existe para los
    locales que cambian el plazo, así no hay columnas con NULL."""
    __tablename__ = 'local_retention_settings'
    __table_args__ = (
        db.CheckConstraint('booking_pii_months > 0', name='ck_local_retention_booking_months'),
    )

    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), primary_key=True)
    booking_pii_months = db.Column(db.Integer, nullable=False, default=18, server_default='18')  # meses desde la cita hasta borrar la reserva
