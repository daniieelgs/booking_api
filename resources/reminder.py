
import jwt
from flask.views import MethodView
from flask_jwt_extended.exceptions import JWTExtendedException
from flask_smorest import Blueprint, abort

from globals import log_exception
from globals import DEBUG, SESSION_GET, log
from helpers.LoggingMiddleware import log_route
from helpers.ReminderConsentController import block_email, normalize_email, public_reminder_info
from helpers.security import decodeToken
from models.local import LocalModel
from resources.booking import getBookingBySession
from schema import BookingSessionParams, ReminderConsentInfoSchema

blp = Blueprint('reminder', __name__, description='Recordatorios de reserva: casilla de consentimiento y baja.')


@blp.route('/local/<string:local_id>/consent')
class ReminderConsentInfo(MethodView):

    @log_route
    @blp.response(404, description='El local no existe.')
    @blp.response(200, ReminderConsentInfoSchema)
    def get(self, local_id, _uuid=None):
        """
        Devuelve si el local tiene los recordatorios activados y el texto de la casilla de consentimiento.
        El frontend solo muestra la casilla si `reminders_enabled` es `true`; el estado de la casilla se envía en
        `reminder_opt_in` al crear la reserva y el servidor guarda una copia de este texto como prueba.
        """
        LocalModel.query.get_or_404(local_id)

        return public_reminder_info(local_id)


@blp.route('/local/<string:local_id>/unsubscribe')
class ReminderUnsubscribe(MethodView):

    @log_route
    @blp.arguments(BookingSessionParams, location='query')
    @blp.response(404, description='La reserva o el token de sesión no existen.')
    @blp.response(400, description='No se ha proporcionado el token de sesión, o la reserva no tiene un email válido.')
    @blp.response(401, description='El token de sesión es inválido.')
    @blp.response(403, description='El token de sesión ha expirado o no pertenece a este local.')
    @blp.response(204, description='El email de la reserva queda dado de baja de los recordatorios (también si ya lo estaba).')
    def post(self, params, local_id, _uuid=None):
        """
        Da de baja de los recordatorios el email de la reserva identificada por el token de sesión del cliente.
        Solo afecta a ese email en este local: no al teléfono ni a otros emails del cliente. Es una acción (`POST`) y
        no un enlace directo para que los escáneres de correo no den de baja a nadie sin querer; el enlace del email
        lleva a una página del frontend que la invoca. La baja solo la levanta el salón a mano.
        """
        token = params[SESSION_GET]
        if token:  # un enlace manipulado es un 401, no un 500 (el helper de reservas no distingue un token mal formado)
            try:
                decodeToken(token)
            except jwt.exceptions.ExpiredSignatureError:
                abort(403, message='The token has expired.')
            except (jwt.exceptions.PyJWTError, JWTExtendedException):
                abort(401, message='Invalid session token.')

        booking = getBookingBySession(token)

        if booking.local_id != local_id:
            log(f"Unsubscribe with a token of another local for booking '{booking.id}'.", uuid=_uuid, level='WARNING')
            abort(403, message='The session token does not belong to this local.')

        email = normalize_email(booking.client_email)
        if not email:
            abort(400, message='The booking has no valid email.')

        try:
            created = block_email(local_id, email)
            log(f"Email of booking '{booking.id}' {'unsubscribed' if created else 'was already unsubscribed'} from reminders.", uuid=_uuid)
        except Exception as e:
            log(f"Error unsubscribing the email of booking '{booking.id}'.", uuid=_uuid, level='ERROR', error=e)
            log_exception()
            abort(500, message=str(e) if DEBUG else 'Could not unsubscribe.')

        return {}
