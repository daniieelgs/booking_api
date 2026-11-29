from db import db


class ReminderConsentModel(db.Model):
    """Decisión explícita sobre los recordatorios que se registró al crear una reserva (prueba del consentimiento).

    Solo existe la fila si el cliente decidió algo: la ausencia equivale a "no acepta" (frontend antiguo o reserva
    anterior a la feature), sin necesidad de columnas NULL en `booking`. El momento de la decisión es
    `booking.datetime_created` (no se repite aquí). La preferencia vigente de un cliente es su última decisión
    (por `booking.datetime_created`): no se guarda aparte.
    """
    __tablename__ = 'reminder_consent'
    __table_args__ = (
        db.UniqueConstraint('booking_id', name='uq_reminder_consent_booking'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), nullable=False)
    accepted = db.Column(db.Boolean, nullable=False)  # estado final de la casilla
    text_version = db.Column(db.String(20), nullable=False)  # versión del texto que vio el cliente
    datetime_created = db.Column(db.DateTime, nullable=False)
