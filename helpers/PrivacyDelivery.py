"""Envío del enlace de un solo uso de las solicitudes de privacidad (#223, #224). Lo ejecuta una tarea de Celery, no la petición HTTP: así la
respuesta es igual de rápida (y de idéntica) haya datos o no, y no se revela quién es cliente por el tiempo que tarda el SMTP."""
import html
from typing import Optional
from urllib.parse import quote

import globals as g
from db import commit
from globals import log
from helpers.EmailController import mail_local_sender
from helpers.Privacy import (KIND_ACCESS, KIND_ERASURE, PrivacyConfigError, find_subject, normalize_identifier, recent_link_exists, register_request, sent_links_today)
from models.local import LocalModel

SUBJECTS = {KIND_ACCESS: 'Tu solicitud de acceso a tus datos personales', KIND_ERASURE: 'Confirma la eliminación de tus datos personales'}
WHAT = {
    KIND_ACCESS: ('Hemos recibido una solicitud para <b>descargar los datos personales</b> que {local} tiene asociados a este correo electrónico.',
                  'Descargar mis datos'),
    KIND_ERASURE: ('Hemos recibido una solicitud para <b>eliminar los datos personales</b> que {local} tiene asociados a este correo electrónico. '
                   'Tus reservas futuras se cancelarán y no se podrá deshacer.', 'Revisar y confirmar la eliminación'),
}


def link_for(kind: str, token: str) -> str:
    """El token va en el fragmento (`#`): no se envía al servidor del frontend, así que no queda en sus registros de acceso ni en el `Referer`."""
    return f'{g.PRIVACY_PAGE_URL}#kind={quote(kind)}&token={quote(token)}'


def render_email(local_name: str, kind: str, link: str) -> str:
    sentence, button = WHAT[kind]
    name, url = html.escape(local_name), html.escape(link, quote=True)
    return (f'<html><head><meta charset="utf-8"><title>{html.escape(SUBJECTS[kind])}</title></head><body style="font-family:Arial,sans-serif;max-width:560px;margin:auto">'
            f'<p>{sentence.format(local=name)}</p>'
            f'<p><a href="{url}" style="display:inline-block;padding:12px 20px;background:#222;color:#fff;text-decoration:none;border-radius:4px">{html.escape(button)}</a></p>'
            f'<p>El enlace funciona <b>una sola vez</b> y caduca en {g.PRIVACY_LINK_TTL_HOURS} horas. No lo reenvíes: quien lo tenga puede usarlo.</p>'
            f'<p>Si no lo has pedido tú, ignora este mensaje: no se hará nada y nadie ha visto tus datos.</p>'
            f'<p style="color:#666;font-size:12px">{name}</p></body></html>')


def process_link_request(local_id: str, kind: str, email: str, phone: Optional[str] = None, _uuid: Optional[str] = None) -> str:
    """Busca los datos del correo y, si hay, registra la solicitud y envía el enlace. Devuelve `no_local`, `recent`, `limited`, `no_data`, `sent` o `failed`.
    Lo que se registra y se loguea no lleva el correo: solo ids y el resultado."""
    if not g.PRIVACY_HMAC_KEY or not g.PRIVACY_PAGE_URL:
        raise PrivacyConfigError('Faltan PRIVACY_HMAC_KEY o PRIVACY_PAGE_URL.')
    channel, value = normalize_identifier(email=email)
    local = LocalModel.query.get(local_id)
    if local is None or not local.local_settings:
        log('Privacy link request for an unknown local; nothing sent.', uuid=_uuid, level='WARNING', event='privacy.request_ignored', local_id=local_id, kind=kind)
        return 'no_local'
    local_id = local.id  # el id canónico, no el texto recibido (la colación de la BD podría haber aceptado una variante)
    if recent_link_exists(local_id, kind, channel, value):
        log('A privacy link was sent recently; not sending another.', uuid=_uuid, event='privacy.request_ignored', local_id=local_id, kind=kind)
        return 'recent'
    if sent_links_today(local_id, kind, channel, value) >= g.PRIVACY_RATE_ID_PER_DAY:
        log('Too many privacy links already sent to this identifier today.', uuid=_uuid, level='WARNING', event='privacy.rate_limited', local_id=local_id, kind=kind, bucket='privacy-id')
        return 'limited'
    subject = find_subject(local_id, channel, value, phone_hint=phone if kind == KIND_ACCESS else None)  # el teléfono solo vale para el acceso; si no pasa las comprobaciones se ignora
    if not subject.has_data():
        register_request(local_id, kind, channel, value, 'no_data')
        log('Privacy link request without data; nothing sent.', uuid=_uuid, event='privacy.request_no_data', local_id=local_id, kind=kind)
        return 'no_data'
    row, token = register_request(local_id, kind, channel, value, 'sent', with_link=True, phone=subject.phone_hint)
    body = render_email(local.name, kind, link_for(kind, token))
    sent = mail_local_sender(local.local_settings, value, SUBJECTS[kind], body, 'html', local.name, location_local=local.location, _uuid=_uuid)
    if not sent:
        row.status, row.token_hash, row.identifier_enc, row.phone_enc, row.datetime_expires = 'failed', None, None, None, None  # un enlace que no salió no debe quedar vivo
        commit()
        log('The privacy link could not be sent.', uuid=_uuid, level='ERROR', event='privacy.link_failed', local_id=local_id, kind=kind, request_id=row.id)
        return 'failed'
    log('Privacy link sent.', uuid=_uuid, event='privacy.link_sent', local_id=local_id, kind=kind, request_id=row.id)
    return 'sent'
