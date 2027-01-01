
from flask_jwt_extended import get_jwt_identity, jwt_required
from helpers.security import ownerOnly
from flask_smorest import Blueprint, abort
from flask.views import MethodView
from sqlalchemy.exc import SQLAlchemyError, IntegrityError

from db import addAndFlush, commit, deleteAndCommit, addAndCommit, rollback

from globals import log_exception
from globals import CONFIRMED_STATUS, DEBUG, PENDING_STATUS
from helpers.BookingController import cancelBooking, createOrUpdateBooking, deserializeBooking, getBookings
from helpers.DatetimeHelper import DATETIME_NOW
from helpers.error.BookingError.AlredyBookingException import AlredyBookingExceptionException
from helpers.error.BookingError.LocalUnavailableException import LocalUnavailableException
from helpers.error.LocalError.LocalNotFoundException import LocalNotFoundException
from models.service import ServiceModel

from models import LocalModel
from models.booking import BookingModel
from models.work_group import WorkGroupModel
from schema import DeleteParams, ServiceListParams, ServiceSchema, ServiceWorkGroup, ServiceWorkGroupListSchema, UpdateParams

from datetime import datetime

blp = Blueprint('service', __name__, description='CRUD de servicios.')

def getAllServices(local_id, include_inactive=False):
    query = LocalModel.query.get_or_404(local_id).work_groups
    if not include_inactive:
        query = query.filter_by(active=True)
    work_groups = query.all()

    services = []

    for wg in work_groups:
        for service in wg.services.all():
            if include_inactive or service.active:
                services.append(service)

    return services

ORPHANED_BOOKINGS_MESSAGE = 'Some past bookings without a worker only keep these services. Deactivate them instead of deleting them.'

def leavesBookingsWithoutLocal(services):
    """Una reserva sin peluquero solo pertenece a su local a través de sus servicios: si se borran todos, la purga y las solicitudes de privacidad
    dejan de verla y sus datos personales se conservarían sin plazo."""
    ids = [service.id for service in services]
    return BookingModel.query.filter(BookingModel.worker_id.is_(None),
                                     BookingModel.services.any(ServiceModel.id.in_(ids)),
                                     ~BookingModel.services.any(ServiceModel.id.notin_(ids))).first() is not None

@blp.route('local/<string:local_id>')
class AllServices(MethodView):

    @blp.arguments(ServiceListParams, location='query')
    @blp.response(404, description='El local no existe.')
    @blp.response(200, ServiceWorkGroupListSchema)
    def get(self, params, local_id):
        """
        Devuelve todos los datos públicos de servicios de un local.
        Por defecto solo devuelve los activos de grupos activos (`include_inactive=true` para incluir los inactivos).
        """
        services = getAllServices(local_id, include_inactive=params['include_inactive'])
        return {'services': services, "total": len(services)}
    
@blp.route('<int:service_id>')
class ServiceById(MethodView):

    @blp.response(404, description='El servicio no existe.')
    @blp.response(200, ServiceWorkGroup)
    def get(self, service_id):
        """
        Devuelve todos los datos del servicio.
        """
        return ServiceModel.query.get_or_404(service_id)
    
    @blp.arguments(UpdateParams, location='query')
    @blp.arguments(ServiceSchema)
    @blp.response(404, description='El servicio no existe, el grupo de trabajo no existe o el grupo de trabajo no pertenece al local.')
    @blp.response(403, description='No tienes permisos para actualizar este servicio.')
    @blp.response(409, description='El servicio ya existe, el servicio tiene reservas con trabajadores en diferentes grupos de trabajo, lLa nueva duración no es compatible con las reservas o el servicio tiene reservas.')
    @blp.response(200, ServiceWorkGroup)
    @jwt_required(refresh=True)
    @ownerOnly
    def put(self, params, service_data, service_id):
        """
        Actualiza los datos del servicio.

        Con `active: false` se desactiva: deja de mostrarse y no admite reservas nuevas, pero las reservas que ya lo tienen lo conservan y se pueden
        modificar. Con `active: true` se vuelve a activar. Cuando no le queden reservas pendientes o confirmadas se puede eliminar.

        Cambiar el precio no afecta a las reservas ya creadas: conservan el que tenían al reservar.
        """
        service = ServiceModel.query.get_or_404(service_id)
        
        if service.work_group.local_id != get_jwt_identity():
            abort(403, message = "You are not allowed to update this service.")
        
        work_group_id = service_data.pop('work_group')
        
        work_group = WorkGroupModel.query.get(work_group_id)
        if work_group is None or work_group.local_id != get_jwt_identity():
            abort(404, message = f"The work group [{work_group_id}] was not found.")
                    
        force = params['force'] if 'force' in params else False
                    
        if not force and work_group_id != service.work_group_id:
            bookings = getBookings(get_jwt_identity(), datetime_init=DATETIME_NOW,datetime_end=None, status=[CONFIRMED_STATUS, PENDING_STATUS], service_id=service.id)
            
            bookings = [booking for booking in bookings if work_group not in list(booking.worker.work_groups.all())]
            
            if bookings:
                abort(409, message = 'The service has bookings with workers on differents work group.')
            
        check_booking = service.duration != service_data['duration']
                                        
        for key, value in service_data.items():
            setattr(service, key, value)
            
        service.work_group = work_group
            
        try:
            addAndFlush(service)
            
            bookings = getBookings(get_jwt_identity(), datetime_init=DATETIME_NOW,datetime_end=None, status=[CONFIRMED_STATUS, PENDING_STATUS], service_id=service.id)
            
            if check_booking and not force:
                for booking in bookings:
                    try:
                        createOrUpdateBooking(deserializeBooking(booking), get_jwt_identity(), booking)
                    except (LocalUnavailableException, AlredyBookingExceptionException) as e:
                        abort(409, message = f"The service has bookings that can not be updated. Booking [{booking.id}]: '{str(e)}'")
            
            commit()
        except IntegrityError as e:
            log_exception()
            rollback()
            abort(409, message = str(e) if DEBUG else 'Could not update the service.')
        except SQLAlchemyError as e:
            log_exception()
            rollback()
            abort(500, message = str(e) if DEBUG else 'Could not update the service.')
        except LocalNotFoundException as e:
            abort(404, message = str(e))
            
        return service
    
    @blp.arguments(DeleteParams, location='query')
    @blp.response(404, description='El servicio no existe.')
    @blp.response(403, description='No tienes permisos para eliminar este servicio.')
    @blp.response(409, description='El servicio tiene reservas pendientes o confirmadas, o hay reservas antiguas sin peluquero que solo tienen este servicio.')
    @blp.response(204, description='El servicio ha sido eliminado.')
    @jwt_required(fresh=True)
    @ownerOnly
    def delete(self, params, service_id):
        """
        Elimina un servicio identificado por ID. Requiere token de acceso.
        """
        
        service = ServiceModel.query.get_or_404(service_id)
        
        if service.work_group.local_id != get_jwt_identity():
            abort(403, message = "You are not allowed to delete this service.")
        
        force = params['force'] if 'force' in params else False
        
        try:
            
            bookings = getBookings(get_jwt_identity(), datetime_init=DATETIME_NOW,datetime_end=None, status=[CONFIRMED_STATUS, PENDING_STATUS], service_id=service.id)
            
            if not force and bookings:
                abort(409, message = 'The service has bookings.')
            
            if leavesBookingsWithoutLocal([service]):
                abort(409, message = ORPHANED_BOOKINGS_MESSAGE)
            
            if force and bookings:
                for booking in bookings:
                    cancelBooking(booking, params['comment'] if 'comment' in params else None) #TODO add comment
            
            deleteAndCommit(service)
            return {}
        except SQLAlchemyError as e:
            log_exception()
            rollback()
            abort(500, message = str(e) if DEBUG else 'Could not delete the service.')
        except LocalNotFoundException as e:
            abort(404, message = str(e))
    
@blp.route('')
class Service(MethodView):

    @blp.arguments(ServiceSchema)
    @blp.response(409, description='El servicio ya existe.')
    @blp.response(404, description='El grupo de trabajo no existe o el grupo de trabajo no pertenece al local.')
    @blp.response(201, ServiceWorkGroup)
    @jwt_required(refresh=True)
    @ownerOnly
    def post(self, service_data):
        """
        Crea un nuevo servicio.
        """
        
        local = LocalModel.query.get(get_jwt_identity())
        
        if local is None:
            abort(404, message = f"The local [{get_jwt_identity()}] was not found.")
        
        work_group_id = service_data.pop('work_group')
                    
        work_group = WorkGroupModel.query.get(work_group_id)
        if work_group is None or work_group.local_id != local.id:
            abort(404, message = f"The work group [{work_group_id}] was not found.")
        
        service = ServiceModel(**service_data)
        service.work_group = work_group
        
        try:
            addAndCommit(service)
        except IntegrityError as e:
            log_exception()
            rollback()
            abort(409, message = str(e) if DEBUG else 'Service alredy exists.')
        except SQLAlchemyError as e:
            log_exception()
            rollback()
            abort(500, message = str(e) if DEBUG else 'Could not create the service.')
        
        return service
    
    @blp.response(404, description='El local no existe.')
    @blp.response(409, description='Hay reservas pendientes o confirmadas, o reservas antiguas sin peluquero que solo tienen estos servicios.')
    @blp.response(204, description='Servicios eliminados.')
    @jwt_required(fresh=True)
    @ownerOnly
    def delete(self):
        """
        Elimina todos los servicios de un local. Requiere token de acceso.
        """
        try:
            services = getAllServices(get_jwt_identity(), include_inactive=True)
            
            bookings = getBookings(get_jwt_identity(), datetime_init=DATETIME_NOW, datetime_end=None, status=[CONFIRMED_STATUS, PENDING_STATUS])
            if any(booking.services for booking in bookings):
                abort(409, message = 'The services have bookings.')
            
            if leavesBookingsWithoutLocal(services):
                abort(409, message = ORPHANED_BOOKINGS_MESSAGE)
            
            deleteAndCommit(*services)
            return {}
        except SQLAlchemyError as e:
            log_exception()
            rollback()
            abort(500, message = str(e) if DEBUG else 'Could not delete the services.')
    
    
    
