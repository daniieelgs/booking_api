from db import db

ENROLLMENT_SOURCES = ('allowlist', 'percent-25', 'percent-50', 'percent-100')


class ReminderEnrollmentModel(db.Model):
    """Inscripción de un cliente en el rollout gradual de un canal. Sin fila = no inscrito.

    En modo `allowlist` solo reciben los inscritos a mano; en `percent` se inscribe a los clientes más frecuentes hasta
    el porcentaje y la inscripción es persistente (nadie sale y entra entre barridos); en `all` no hace falta fila.
    `source` dice en qué etapa se inscribió, para poder retroceder una etapa. El momento es `datetime_created`.
    """
    __tablename__ = 'reminder_enrollment'
    __table_args__ = (
        db.UniqueConstraint('client_id', 'channel', name='uq_enrollment_client_channel'),
        db.CheckConstraint("channel IN ('email', 'whatsapp')", name='ck_enrollment_channel'),
        db.CheckConstraint("source IN (%s)" % ', '.join("'%s'" % s for s in ENROLLMENT_SOURCES),
                           name='ck_enrollment_source'),
    )

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False)
    channel = db.Column(db.String(10), nullable=False)
    source = db.Column(db.String(12), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
