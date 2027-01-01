from sqlalchemy import select

from db import db
from models.service import ServiceModel


def _current_price(context):
    """Precio vigente del servicio al insertar la línea. En MariaDB también lo pone el disparador (#340); esto cubre SQLite y deja el valor en un solo sitio."""
    service_id = context.get_current_parameters()['service_id']
    return context.connection.execute(select(ServiceModel.price).where(ServiceModel.id == service_id)).scalar()


class ServiceBookingModel(db.Model):
    __tablename__ = 'service_booking'
    
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey('service.id'), nullable=False)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), nullable=False)
    price = db.Column(db.Float, nullable=True, default=_current_price)  # precio con el que se reservó; NULL = el vigente
    datetime_created = db.Column(db.DateTime, nullable=True)
    datetime_updated = db.Column(db.DateTime, nullable=True)
    
    service = db.relationship('ServiceModel', backref=db.backref('service_bookings', passive_deletes=True))  # sin esto, borrar un servicio usado daba 500
    booking = db.relationship('BookingModel', backref=db.backref('service_bookings', passive_deletes=True))  # la BD borra las filas (cascada, #220)