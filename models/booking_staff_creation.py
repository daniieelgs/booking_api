from db import db


class BookingStaffCreationModel(db.Model):
    """Peluquero que creó la reserva desde el backoffice (#248). Solo existe para las de origen `S`: así `booking` no
    necesita una columna con NULL para las demás. Se borra con la reserva (`ON DELETE CASCADE`) o con el peluquero."""
    __tablename__ = 'booking_staff_creation'

    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id', ondelete='CASCADE'), nullable=False)

    booking = db.relationship('BookingModel', back_populates='staff_creation')
    worker = db.relationship('WorkerModel')
