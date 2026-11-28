from db import db


class ReminderEnrollmentModel(db.Model):
    """Inscripción persistente y auditable de un cliente en el rollout de un canal (por canal, no global)."""
    __tablename__ = 'reminder_enrollment'
    __table_args__ = (
        db.UniqueConstraint('client_id', 'channel', name='uq_enrollment_client_channel'),
    )

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False)
    channel = db.Column(db.String(10), nullable=False)  # email / whatsapp
    source = db.Column(db.String(20), nullable=False)  # allowlist / percent-25 / percent-50 / percent-100 / all
    enrolled_at = db.Column(db.DateTime, nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)
    datetime_updated = db.Column(db.DateTime, nullable=False)
