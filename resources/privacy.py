import jwt
from flask import Response, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort

import globals as g
from globals import DEBUG, is_email_test_mode, log
from helpers import RateLimit
from helpers.error.SecurityError.AdminTokenIdentityException import AdminTokenIdentityException
from helpers.error.SecurityError.AdminTokenRoleException import AdminTokenRoleException
from helpers.error.SecurityError.NoTokenProvidedException import NoTokenProvidedException
from helpers.error.SecurityError.TokenNotFound import TokenNotFoundException
from helpers.LoggingMiddleware import log_route
from helpers.Privacy import (CHANNEL_ADMIN, CHANNEL_EMAIL, KIND_ACCESS, find_subject, consume_link, identifier_hmac, normalize_identifier, peek_link,
                             register_request, release_link, report_zip)
from helpers.security import check_admin_request
from models.local import LocalModel
from schema import (PrivacyAcceptedSchema, PrivacyAdminSubjectSchema, PrivacyLinkRequestSchema, PrivacyLinkStatusSchema, PrivacyTokenSchema)

blp = Blueprint('privacy', __name__, description='Derechos de acceso y supresión de datos personales (públicos, con enlace de un solo uso).')
admin_blp = Blueprint('privacy_admin', __name__, description='Derechos de acceso y supresión atendidos por el administrador.')

ACCEPTED = {'message': 'Si hay datos asociados a ese correo, recibirás un mensaje con las instrucciones.'}
INVALID_LINK = 'El enlace no es válido, ha caducado o ya se usó.'


def _require_public():
    """Los endpoints públicos están apagados hasta que el frontend tenga el formulario (`PRIVACY_PUBLIC_ENABLED`); el 404 es el de una ruta que no existe."""
    if not g.PRIVACY_PUBLIC_ENABLED:
        abort(404)


def _enqueue(local_id, kind, email, _uuid):
    """Encola el envío. El correo viaja en los argumentos de la tarea hasta que se ejecuta (el broker es privado y no guarda resultados); los logs no lo llevan."""
    from celery_app.tasks import send_privacy_link
    if is_email_test_mode():
        from helpers.PrivacyDelivery import process_link_request
        return process_link_request(local_id, kind, email, _uuid=_uuid)
    return send_privacy_link.delay(local_id, kind, email, _uuid=_uuid)


def request_link(kind, body, _uuid):
    """Lógica común de las solicitudes públicas: la respuesta es **la misma** exista o no el dato, y no depende de cuánto tarde el correo."""
    _require_public()
    if body.get('website'):  # campo trampa: se responde igual y no se hace nada
        log('Privacy request ignored (honeypot).', uuid=_uuid, level='WARNING', event='privacy.request_ignored', kind=kind)
        return ACCEPTED
    if body.get('phone'):
        abort(422, message='Por ahora solo se puede pedir por correo electrónico.')
    try:
        channel, value = normalize_identifier(email=body.get('email'))
    except ValueError as e:
        abort(422, message=str(e))
    if not g.PRIVACY_HMAC_KEY or not g.PRIVACY_PAGE_URL:
        log('Privacy requests are enabled but PRIVACY_HMAC_KEY or PRIVACY_PAGE_URL is missing.', uuid=_uuid, level='ERROR', event='privacy.not_configured')
        abort(503, message='Este servicio no está disponible ahora mismo.')
    for bucket, key, limit, window in (('privacy-ip', request.remote_addr or '-', g.PRIVACY_RATE_IP_PER_HOUR, 3600),
                                       ('privacy-id', f'{body["local_id"]}|{value}', g.PRIVACY_RATE_ID_PER_DAY, 86400)):
        verdict = RateLimit.hit(bucket, key, limit, window)
        if not verdict.allowed:
            log('Privacy request rate-limited.', uuid=_uuid, level='WARNING', event='privacy.rate_limited', kind=kind, bucket=bucket)
            abort(503 if verdict.unavailable else 429, message='Demasiadas solicitudes. Inténtalo más tarde.', headers={'Retry-After': str(verdict.retry_after)})
    _enqueue(body['local_id'], kind, body['email'], _uuid)
    log('Privacy request accepted.', uuid=_uuid, event='privacy.request_accepted', kind=kind, local_id=body['local_id'])
    return ACCEPTED


@blp.route('access-request')
class AccessRequest(MethodView):

    @log_route
    @blp.arguments(PrivacyLinkRequestSchema)
    @blp.response(503, description='El servicio no está configurado o el limitador no responde.')
    @blp.response(429, description='Demasiadas solicitudes (por IP o por correo). Lleva `Retry-After`.')
    @blp.response(422, description='Falta el correo, no es válido o se pidió un teléfono.')
    @blp.response(404, description='El servicio de solicitudes está apagado.')
    @blp.response(202, PrivacyAcceptedSchema, description='Respuesta idéntica haya o no datos asociados al correo.')
    def post(self, body, _uuid=None):
        """
        Pide el informe de los datos personales (derecho de acceso). Si hay datos, se envía al correo indicado un enlace de un solo uso;
        la respuesta es siempre la misma para no revelar quién es cliente.
        """
        return request_link(KIND_ACCESS, body, _uuid), 202


@blp.route('link-status')
class LinkStatus(MethodView):

    @log_route
    @blp.arguments(PrivacyTokenSchema)
    @blp.response(404, description='El enlace no es válido, ha caducado o ya se usó.')
    @blp.response(200, PrivacyLinkStatusSchema)
    def post(self, body, _uuid=None):
        """
        Dice de qué es un enlace vigente (acceso o supresión) **sin consumirlo**, para que el frontend muestre la página correcta.
        """
        _require_public()
        row = peek_link(body['token'])
        if row is None:
            abort(404, message=INVALID_LINK)
        return {'kind': row.kind, 'expires': row.datetime_expires.isoformat()}


@blp.route('access-request/confirm')
class AccessConfirm(MethodView):

    @log_route
    @blp.arguments(PrivacyTokenSchema)
    @blp.response(500, description='No se pudo generar el informe; el enlace sigue vivo para reintentar.')
    @blp.response(404, description='El enlace no es válido, ha caducado o ya se usó.')
    @blp.response(200, description='ZIP con el informe (`informe.txt`, `datos.json` y un CSV por tabla). Se genera al vuelo y no se guarda.')
    def post(self, body, _uuid=None):
        """
        Consume el enlace y descarga el ZIP con los datos. Es un `POST` a propósito: abrir el enlace (o un escáner de correo) no lo gasta.
        """
        _require_public()
        consumed = consume_link(body['token'], KIND_ACCESS)
        if consumed is None:
            abort(404, message=INVALID_LINK)
        row, value = consumed
        try:
            local = LocalModel.query.get(row.local_id)
            settings = local.local_settings if local else None
            data = report_zip(find_subject(row.local_id, row.channel, value), local.name if local else '', (settings.email_contact if settings else '') or '')
        except Exception as e:
            release_link(row, body['token'], value)
            log('The privacy report failed; the link was released.', uuid=_uuid, level='ERROR', event='privacy.report_failed', local_id=row.local_id, request_id=row.id, error=e)
            abort(500, message=str(e) if DEBUG else 'No se pudo generar el informe. Inténtalo de nuevo.')
        log('Privacy report delivered.', uuid=_uuid, event='privacy.report_delivered', local_id=row.local_id, request_id=row.id)
        return Response(data, mimetype='application/zip', headers={'Content-Disposition': 'attachment; filename="mis-datos.zip"', 'Cache-Control': 'no-store'})


def admin_token_id():
    """Id del token del administrador que hace la petición, o aborta con 401/403."""
    try:
        token_id, _ = check_admin_request(request)
        return token_id
    except NoTokenProvidedException:
        abort(401, message='Missing Authorization Header.')
    except jwt.exceptions.PyJWTError:
        abort(401, message='The token is not valid or has expired.')
    except (AdminTokenIdentityException, AdminTokenRoleException):
        abort(403, message='You are not allowed to use this endpoint.')
    except TokenNotFoundException:
        abort(401, message='The token does not exist.')


def admin_subject(body):
    try:
        channel, value = normalize_identifier(email=body.get('email'), phone=body.get('phone'))
    except ValueError as e:
        abort(422, message=str(e))
    local = LocalModel.query.get(body['local_id'])
    if local is None:
        abort(404, message='El local no existe.')
    return local, channel, value


@admin_blp.route('client/report')
class AdminReport(MethodView):

    @log_route
    @admin_blp.arguments(PrivacyAdminSubjectSchema)
    @admin_blp.response(422, description='Falta el correo o el teléfono, o no son válidos.')
    @admin_blp.response(404, description='El local no existe o no hay datos de esa persona.')
    @admin_blp.response(403, description='No tienes permisos para usar este endpoint.')
    @admin_blp.response(401, description='Falta cabecera de autorización o el token no es válido.')
    @admin_blp.response(200, description='ZIP con el informe completo de esa persona en ese local.')
    def post(self, body, _uuid=None):
        """
        Informe de acceso de una persona (por correo **o** teléfono) para atender una solicitud que llegó por otra vía. Deja constancia en el registro de
        solicitudes. El identificador va en el cuerpo y no en la URL para que no quede en los registros de acceso.
        """
        token_id = admin_token_id()
        local, channel, value = admin_subject(body)
        subject = find_subject(local.id, channel, value)
        if not subject.has_data():
            register_request(local.id, KIND_ACCESS, CHANNEL_ADMIN, value, 'no_data', admin_token_id=token_id)
            abort(404, message='No hay datos de esa persona en ese local.')
        settings = local.local_settings
        data = report_zip(subject, local.name, (settings.email_contact if settings else '') or '')
        row, _ = register_request(local.id, KIND_ACCESS, CHANNEL_ADMIN, value, 'completed', admin_token_id=token_id)
        log('Privacy report generated by an administrator.', uuid=_uuid, event='privacy.admin_report', local_id=local.id, request_id=row.id, via=channel)
        return Response(data, mimetype='application/zip', headers={'Content-Disposition': 'attachment; filename="datos.zip"', 'Cache-Control': 'no-store'})
