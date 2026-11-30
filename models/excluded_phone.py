from db import db


class ExcludedPhoneModel(db.Model):
    """Teléfono que **no identifica a un cliente** de un local: de prueba, del propio salón al apuntar citas de sus clientes o
    inventado por quien no quiere dar el suyo. Lo mantiene el salón (`scripts/excluded_phones.py`).

    Meter un teléfono aquí equivale a que ese número no existiera como cliente: no cuenta en el despliegue gradual (ni en el
    universo del porcentaje, ni en el ranking de frecuencia, ni se inscribe), no recibe WhatsApp y su consentimiento se mira
    solo por reserva (la última decisión del "cliente" mezclaría a personas distintas). El email sigue su camino normal: cada
    reserva con email y consentimiento recibe su recordatorio cuando el local está en modo `all`. Es independiente de las
    bajas (`blocked_email`, `blocked_phone`), que son decisiones del cliente.

    `reason` es texto libre (por ejemplo "test", "salon", "relleno").
    """
    __tablename__ = 'local_reminder_excluded_phone'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'phone_norm', name='uq_excluded_phone_local_phone'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    phone_norm = db.Column(db.String(20), nullable=False)  # E.164 sin espacios ni '+'
    reason = db.Column(db.String(100), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
