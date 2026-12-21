from datetime import timedelta
from db import db

from sqlalchemy.orm import column_property
from sqlalchemy import select, join, text

from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from models.booking_origin import BookingOriginModel  # noqa: F401  (la FK `origin` necesita la tabla en el metadata)
from models.booking_staff_creation import BookingStaffCreationModel  # noqa: F401

class BookingModel(db.Model):
    __tablename__ = 'booking'
    __table_args__ = (
        # el barrido de recordatorios filtra por estado y ventana de fecha de la cita
        db.Index('ix_booking_status_datetime_init', 'status_id', 'datetime_init'),
        db.Index('ix_booking_datetime_updated', 'datetime_updated', 'id'),  # el ETL del almacén lee por aquí (#222)
        db.Index('ix_booking_worker_datetime_init', 'worker_id', 'datetime_init'),  # agenda de un trabajador por rango
        # buscador de clientes (#267): índice que cubre la consulta (nombre, correo, cliente y fecha de la reserva) para que buscar recorra solo el índice de los peluqueros del local, no las filas
        db.Index('ix_booking_worker_search', 'worker_id', 'client_name', 'client_email', 'client_id', 'datetime_init'),
    )

    id = db.Column(db.Integer, primary_key=True)
    datetime_init = db.Column(db.DateTime, nullable=False)
    datetime_end = db.Column(db.DateTime, nullable=False)
    client_name = db.Column(db.String(45))
    client_tlf = db.Column(db.String(13))
    client_email = db.Column(db.String(70))
    comment = db.Column(db.Text)
    status_id = db.Column(db.Integer, db.ForeignKey('status.id'), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=True)
    datetime_updated = db.Column(db.DateTime, nullable=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), nullable=True)
    email_confirm = db.Column(db.Boolean, nullable=False, default=False)
    email_confirmed = db.Column(db.Boolean, nullable=False, default=False)
    email_cancelled = db.Column(db.Boolean, nullable=False, default=False)
    email_updated = db.Column(db.Boolean, nullable=False, default=False)
    uuid_log = db.Column(db.String(36), nullable=True)
    server_name = db.Column(db.String(100), nullable=True)
    # Cliente (por teléfono normalizado) al que pertenece la reserva; NULL solo si no tiene un teléfono utilizable
    client_id = db.Column(db.Integer, db.ForeignKey('client.id', ondelete='SET NULL'), nullable=True, index=True)
    # Quién la creó (#248): `W` web, `S` peluquero, `O` dueña, `A` administrador. Nunca cambia al modificar la reserva.
    origin = db.Column(db.String(1), db.ForeignKey('booking_origin.code'), nullable=False, default='W', server_default='W')
    
    status = db.relationship('StatusModel', back_populates='bookings')
    services = db.relationship(
        'ServiceModel',
        secondary='service_booking',
        back_populates='bookings',
        overlaps="booking,service_bookings,service"
    )
    worker = db.relationship('WorkerModel', back_populates='bookings')
    staff_creation = db.relationship('BookingStaffCreationModel', back_populates='booking', uselist=False, cascade='all, delete-orphan',
                                     passive_deletes=True, lazy='selectin')  # una consulta por lote al listar, no una por reserva
    
    @property
    def local_id(self):
        
        work_group_worker = db.session.query(WorkGroupWorkerModel).filter_by(worker_id=self.worker_id).first()
        if work_group_worker:
            work_group = db.session.query(WorkGroupModel).filter_by(id=work_group_worker.work_group_id).first()
            if work_group:
                return work_group.local_id
        return None
    
    @property
    def work_group_id(self):
        
        work_group_worker = db.session.query(WorkGroupWorkerModel).filter_by(worker_id=self.worker_id).first()
        if work_group_worker:
            return work_group_worker.work_group_id
        return None
    
    # @property
    # def datetime_end(self):
    #     total_duration = sum(service_booking.service.duration for service_booking in self.service_bookings)

    #     if self.datetime:
    #         datetime_end = self.datetime + timedelta(minutes=total_duration)
    #         return datetime_end
    #     else:
    #         return None
        
    @property
    def total_price(self):
        # Suma sobre `services` (que el listado ya trae cargado), no sobre `service_bookings`: así no hay una consulta más por reserva
        return sum(service.price for service in self.services)
