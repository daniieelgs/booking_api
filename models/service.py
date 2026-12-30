from sqlalchemy import UniqueConstraint
from db import db

class ServiceModel(db.Model):
    __tablename__ = 'service'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(45), nullable=False)
    duration = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Float, nullable=False)
    work_group_id = db.Column(db.Integer, db.ForeignKey('work_group.id'), nullable=False)
    description = db.Column(db.Text)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default='1')  # inactivo: no se ofrece ni admite reservas nuevas
    datetime_created = db.Column(db.DateTime, nullable=True)
    datetime_updated = db.Column(db.DateTime, nullable=True)
    
    work_group = db.relationship('WorkGroupModel', back_populates='services')
    bookings = db.relationship(
        'BookingModel',
        secondary='service_booking',
        back_populates='services',
        overlaps="service,service_bookings,booking"
    )
    
    __table_args__ = (UniqueConstraint('name', 'work_group_id', name='name'),)