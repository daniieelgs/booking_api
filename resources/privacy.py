import ipaddress

import jwt
from flask import Response, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort

import globals as g
from globals import DEBUG, is_email_test_mode, log
from db import rollback
from helpers import RateLimit
from helpers.error.SecurityError.AdminTokenIdentityException import AdminTokenIdentityException
from helpers.error.SecurityError.AdminTokenRoleException import AdminTokenRoleException
from helpers.error.SecurityError.NoTokenProvidedException import NoTokenProvidedException
from helpers.error.SecurityError.TokenNotFound import TokenNotFoundException
from helpers.LoggingMiddleware import log_route
from helpers.PhoneHelper import normalize_phone
from helpers.Erasure import erase
from helpers.PrivacyKeys import PrivacyConfigError
from helpers.Privacy import (CHANNEL_ADMIN, CHANNEL_EMAIL, KIND_ACCESS, KIND_ERASURE, find_subject, consume_link, identifier_hmac, normalize_identifier, peek_link,
                             register_request, release_link, report_zip)
from helpers.security import check_admin_request
from models.local import LocalModel
from schema import (PrivacyAcceptedSchema, PrivacyAdminErasureSchema, PrivacyAdminSubjectSchema, PrivacyErasureResultSchema, PrivacyLinkRequestSchema, PrivacyLinkStatusSchema, PrivacyTokenSchema)

blp = Blueprint('privacy', __name__, description='Derechos de acceso y supresión de datos personales (públicos, con enlace de un solo uso).')
admin_blp = Blueprint('privacy_admin', __name__, description='Derechos de acceso y supresión atendidos por el administrador.')

ACCEPTED = {'message': 'Si hay datos asociados a ese correo, recibirás un mensaje con las instrucciones.'}
INVALID_LINK = 'El enlace no es válido, ha caducado o ya se usó.'


def _require_public():
    """Los endpoints públicos están apagados hasta que el frontend tenga el formulario (`PRIVACY_PUBLIC_ENABLED`); el 404 es el de una ruta que no existe."""
    if not g.PRIVACY_PUBLIC_ENABLED:
        abort(404)


def _enqueue(local_id, kind, email, phone, _uuid):
    """Encola el envío. El correo (y el teléfono, si hay) viajan en los argumentos de la tarea hasta que se ejecuta (el broker es privado y no guarda resultados); los logs no los llevan."""
    from celery_app.tasks import send_privacy_link
    if is_email_test_mode():
        from helpers.PrivacyDelivery import process_link_request
        return process_link_request(local_id, kind, email, phone=phone, _uuid=_uuid)
    return send_privacy_link.delay(local_id, kind, email, phone=phone, _uuid=_uuid)


def _ip_key(ip):
    """IPv4 tal cual; IPv6 agrupada por /64 (un atacante con un bloque /64 tiene miles de millones de direcciones)."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip or '-'
    return str(ipaddress.ip_network(f'{address}/64', strict=False)) if address.version == 6 else str(address)


def request_link(kind, body, _uuid):
    """Lógica común de las solicitudes públicas: la respuesta es **la misma** exista o no el dato, y no depende de cuánto tarde el correo."""
    _require_public()
    if body.get('website'):  # campo trampa: se responde igual y no se hace nada
        log('Privacy request ignored (honeypot).', uuid=_uuid, level='WARNING', event='privacy.request_ignored', kind=kind)
        return ACCEPTED
    phone = None
    if body.get('phone'):
        if kind != KIND_ACCESS:
            abort(422, message='El teléfono solo se usa para pedir el informe de acceso.')
        phone = normalize_phone(body['phone'])
        if not phone:
            abort(422, message='El teléfono no es un móvil utilizable.')
    try:
        channel, value = normalize_identifier(email=body.get('email'))
    except ValueError as e:
        abort(422, message=str(e))
    if not g.PRIVACY_HMAC_KEY or not g.PRIVACY_PAGE_URL:
        log('Privacy requests are enabled but PRIVACY_HMAC_KEY or PRIVACY_PAGE_URL is missing.', uuid=_uuid, level='ERROR', event='privacy.not_configured')
        abort(503, message='Este servicio no está disponible ahora mismo.')
    # Por IP se rechaza con 429. Por correo **no**: un 429 lo podría provocar un tercero para impedir que el titular ejerza su derecho, y delataría el correo. El límite
    # por correo (sin el local, para que no se evada variándolo) se aplica en silencio: pasado el cupo no se encola nada y la respuesta sigue siendo la misma 202.
    verdict = RateLimit.hit('privacy-ip', _ip_key(request.remote_addr), g.PRIVACY_RATE_IP_PER_HOUR, 3600)
    if not verdict.allowed:
        log('Privacy request rate-limited.', uuid=_uuid, level='WARNING', event='privacy.rate_limited', kind=kind, bucket='privacy-ip')
        abort(503 if verdict.unavailable else 429, message='Demasiadas solicitudes. Inténtalo más tarde.', headers={'Retry-After': str(verdict.retry_after)})
    if not RateLimit.hit('privacy-id', f'{kind}|{value}', g.PRIVACY_RATE_ID_PER_DAY * 4, 86400).allowed:  # tope de encolado; el de envíos reales está en la tarea
        log('Privacy request over the per-address cap; not queued.', uuid=_uuid, level='WARNING', event='privacy.rate_limited', kind=kind, bucket='privacy-id')
        return ACCEPTED
    _enqueue(body['local_id'], kind, value, phone, _uuid)
    log('Privacy request accepted.', uuid=_uuid, event='privacy.request_accepted', kind=kind, local_id=body['local_id'])
    return ACCEPTED


@blp.route('access-request')
class AccessRequest(MethodView):

    @log_route
    @blp.arguments(PrivacyLinkRequestSchema)
    @blp.response(503, description='El servicio no está configurado o el limitador no responde.')
    @blp.response(429, description='Demasiadas solicitudes (por IP o por correo). Lleva `Retry-After`.')
    @blp.response(422, description='Falta el correo, no es válido, o el teléfono opcional no es un móvil utilizable.')
    @blp.response(404, description='El servicio de solicitudes está apagado.')
    @blp.response(202, PrivacyAcceptedSchema, description='Respuesta idéntica haya o no datos asociados al correo.')
    def post(self, body, _uuid=None):
        """
        Pide el informe de los datos personales (derecho de acceso). Si hay datos, se envía al correo indicado un enlace de un solo uso;
        la respuesta es siempre la misma para no revelar quién es cliente. El `phone` es opcional: si consta en una reserva ya pasada y Hecha de ese correo (y no está en la
        lista de teléfonos excluidos del local), el informe lo muestra completo y añade los correos ocultos de otras reservas con él; si no, se ignora sin avisar.
        """
        return request_link(KIND_ACCESS, body, _uuid), 202


@blp.route('erasure-request')
class ErasureRequest(MethodView):

    @log_route
    @blp.arguments(PrivacyLinkRequestSchema)
    @blp.response(503, description='El servicio no está configurado o el limitador no responde.')
    @blp.response(429, description='Demasiadas solicitudes desde esa IP. Lleva `Retry-After`.')
    @blp.response(422, description='Falta el correo, no es válido o se pidió un teléfono.')
    @blp.response(404, description='El servicio de solicitudes está apagado.')
    @blp.response(202, PrivacyAcceptedSchema, description='Respuesta idéntica haya o no datos asociados al correo.')
    def post(self, body, _uuid=None):
        """
        Pide la supresión de los datos personales (derecho al olvido). **No borra nada**: si hay datos, se envía al correo indicado un enlace de un solo uso
        y el borrado solo se ejecuta al confirmarlo. La respuesta es siempre la misma.
        """
        return request_link(KIND_ERASURE, body, _uuid), 202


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
            phone = getattr(row, 'phone_hint', None)
            data = report_zip(find_subject(row.local_id, row.channel, value, phone_hint=phone), local.name if local else '', (settings.email_contact if settings else '') or '', mask_phones=True)
        except Exception as e:
            rollback()  # si el fallo fue de BD, la sesión queda inservible hasta entonces
            try:
                release_link(row, body['token'], value, getattr(row, 'phone_hint', None))
            except Exception as release_error:
                log('The privacy link could not be released.', uuid=_uuid, level='ERROR', event='privacy.report_failed', request_id=row.id, error=release_error)
            log('The privacy report failed; the link was released.', uuid=_uuid, level='ERROR', event='privacy.report_failed', local_id=row.local_id, request_id=row.id, error=e)
            abort(500, message=str(e) if DEBUG else 'No se pudo generar el informe. Inténtalo de nuevo.')
        log('Privacy report delivered.', uuid=_uuid, event='privacy.report_delivered', local_id=row.local_id, request_id=row.id)
        return Response(data, mimetype='application/zip', headers={'Content-Disposition': 'attachment; filename="mis-datos.zip"', 'Cache-Control': 'no-store'})


@blp.route('erasure-request/confirm')
class ErasureConfirm(MethodView):

    @log_route
    @blp.arguments(PrivacyTokenSchema)
    @blp.response(500, description='No se pudo suprimir; no se ha borrado nada y el enlace sigue vivo para reintentar.')
    @blp.response(404, description='El enlace no es válido, ha caducado o ya se usó.')
    @blp.response(200, PrivacyErasureResultSchema)
    def post(self, body, _uuid=None):
        """
        Consume el enlace y **suprime los datos**: borra las reservas (las futuras se cancelan y se avisa al cliente), su ficha de cliente y sus consentimientos,
        y conserva su baja de recordatorios solo en forma seudonimizada. Irreversible. Es un `POST` a propósito: abrir el enlace no ejecuta nada.
        """
        _require_public()
        if not g.PRIVACY_HMAC_KEY:  # antes de consumir el enlace: sin clave no se puede suprimir del todo
            log('Erasure requested but PRIVACY_HMAC_KEY is missing.', uuid=_uuid, level='ERROR', event='privacy.not_configured')
            abort(503, message='Este servicio no está disponible ahora mismo.')
        consumed = consume_link(body['token'], KIND_ERASURE)
        if consumed is None:
            abort(404, message=INVALID_LINK)
        row, value = consumed
        try:
            local = LocalModel.query.get(row.local_id)
            result = erase(find_subject(row.local_id, row.channel, value), local, uuid=_uuid)
        except Exception as e:
            rollback()
            try:
                release_link(row, body['token'], value)
            except Exception as release_error:
                log('The privacy link could not be released.', uuid=_uuid, level='ERROR', event='privacy.report_failed', request_id=row.id, error=release_error)
            log('The erasure failed; the link was released.', uuid=_uuid, level='ERROR', event='privacy.report_failed', local_id=row.local_id, request_id=row.id, error=e)
            abort(500, message=str(e) if DEBUG else 'No se pudo completar la supresión. Inténtalo de nuevo.')
        return {'status': 'erased' if result.bookings or result.clients or result.blocklist_pseudonymized else 'no_data', **result.as_dict()}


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


@admin_blp.route('client')
class AdminErasure(MethodView):

    @log_route
    @admin_blp.arguments(PrivacyAdminErasureSchema)
    @admin_blp.response(422, description='Falta el correo o el teléfono, no son válidos, o se pide borrar sin `confirm`.')
    @admin_blp.response(404, description='El local no existe.')
    @admin_blp.response(403, description='No tienes permisos para usar este endpoint.')
    @admin_blp.response(401, description='Falta cabecera de autorización o el token no es válido.')
    @admin_blp.response(200, PrivacyErasureResultSchema)
    def delete(self, body, _uuid=None):
        """
        Suprime los datos de una persona (por correo **o** teléfono) a petición suya por otra vía. Irreversible: exige `confirm: true`, y con `dry_run: true`
        solo cuenta lo que haría. Idempotente: repetirlo devuelve `no_data`. Haz una copia reciente de la BD antes de usarlo en producción.
        """
        token_id = admin_token_id()
        local, channel, value = admin_subject(body)
        if not body['dry_run'] and not body['confirm']:
            abort(422, message='Borrar es irreversible: envía `confirm: true` (o `dry_run: true` para ver antes qué se borraría).')
        if not body['dry_run'] and not g.PRIVACY_HMAC_KEY:
            abort(503, message='Falta PRIVACY_HMAC_KEY: sin ella no se puede seudonimizar la baja de recordatorios y la supresión quedaría a medias.')
        subject = find_subject(local.id, channel, value)
        result = erase(subject, local, dry_run=True, uuid=_uuid)
        if not body['dry_run'] and result.distinct_emails > 1 and not body['accept_shared']:
            abort(422, message=f'Ese teléfono aparece en reservas de {result.distinct_emails} correos distintos (¿lo comparten varias personas?). Borrarlo avisa y borra las reservas de todas. '
                               'Revísalo con `dry_run: true` y, si es lo que se quiere, repite con `accept_shared: true`.')
        result = erase(subject, local, dry_run=body['dry_run'], uuid=_uuid) if not body['dry_run'] else result
        if body['dry_run']:
            return {'status': 'dry_run', **result.as_dict()}
        status = 'erased' if result.bookings or result.clients or result.blocklist_pseudonymized else 'no_data'
        row, _ = register_request(local.id, KIND_ERASURE, CHANNEL_ADMIN, value, 'completed' if status == 'erased' else 'no_data', admin_token_id=token_id)
        log('Privacy erasure done by an administrator.', uuid=_uuid, event='privacy.erasure_done', local_id=local.id, request_id=row.id, via=channel)
        return {'status': status, **result.as_dict()}
