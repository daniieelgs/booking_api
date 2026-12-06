from db import db

# Finalidades para las que un cliente puede aceptar o rechazar algo. Catálogo (no un CHECK): que un negocio quiera
# promociones o fidelización es un INSERT aquí (y su casilla propia, sin premarcar), no un ALTER sobre una BD que comparten
# dos servidores. La clave es el propio código, así las consultas no necesitan JOIN.
PURPOSE_REMINDERS = 'reminders'
PREFERENCE_PURPOSES = {
    PURPOSE_REMINDERS: 'Recordatorios de cita',
}


class PreferencePurposeModel(db.Model):
    """Catálogo de finalidades de las preferencias de un cliente (hoy solo `reminders`)."""
    __tablename__ = 'preference_purpose'

    code = db.Column(db.String(20), primary_key=True)
    description = db.Column(db.String(100), nullable=False)


class ClientPreferenceModel(db.Model):
    """Decisión vigente de un cliente sobre una finalidad (hoy, los recordatorios). Una fila por cliente y finalidad.

    Es la última decisión explícita del cliente y vive con él, no con la reserva: sobrevive al borrado de las reservas a los
    12 meses y se borra con el cliente (`ON DELETE CASCADE`). `consent_text` es la copia del texto que vio cuando decidió y
    `datetime_created` el instante (UTC) de esa decisión: juntos son la prueba de lo que aceptó y cuándo. Una decisión nueva
    sustituye a la anterior (no se acumula histórico). Sin fila = nunca decidió (los recordatorios lo tratan como "no acepta"
    en cada reserva, que lleva su propia casilla en `reminder_consent`). No tiene columnas NULL.

    La baja por enlace del correo no vive aquí: es un bloqueo técnico del destino (`blocked_email`) que gana a cualquier casilla.
    """
    __tablename__ = 'client_preference'
    __table_args__ = (
        db.UniqueConstraint('client_id', 'purpose', name='uq_client_preference_client_purpose'),
    )

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False)
    purpose = db.Column(db.String(20), db.ForeignKey('preference_purpose.code'), nullable=False)
    accepted = db.Column(db.Boolean, nullable=False)
    consent_text = db.Column(db.String(255), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)  # UTC: el momento de la decisión
