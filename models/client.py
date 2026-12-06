from db import db


class ClientModel(db.Model):
    """Cliente de un local, reconocido por su teléfono normalizado (no hay cuentas de usuario).

    Es solo la identidad: no guarda preferencias ni métricas en sus columnas. La preferencia vigente del cliente vive en
    `client_preference` (una fila por finalidad, con su texto y fecha: sobrevive al borrado de las reservas); la casilla de
    cada reserva, en `reminder_consent`; la frecuencia se calcula sobre `booking`. El email y el nombre se leen de la reserva
    en cada envío.
    """
    __tablename__ = 'client'
    __table_args__ = (
        db.UniqueConstraint('local_id', 'phone_norm', name='uq_client_local_phone'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    phone_norm = db.Column(db.String(20), nullable=False)  # E.164 sin espacios ni '+', p. ej. 34600000000
    datetime_created = db.Column(db.DateTime, nullable=False)  # UTC, como el resto de `datetime_created`
