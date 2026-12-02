"""Vista previa de un correo (#189): renderiza una plantilla con los datos de una reserva existente y la envía SOLO a una dirección
de desarrollo, con un resumen al terminar. Lo usa `scripts/send_reminder_preview.py`.

Usa el mismo `render_page` y el mismo envío por SMTP que el correo real, así que lo que se recibe es lo que recibiría un cliente. No
crea filas `reminder`, no pasa por el barrido ni por las reglas de elegibilidad y no toca la reserva. Cada envío gasta cuota real del
proveedor SMTP. Por defecto no escribe en la BD (salvo ese contador de cuota); con `real_links` genera un token de la reserva
(escribe en `session_token`) para poder probar de verdad los botones de cancelar y de baja.
"""
import datetime
import hashlib
from dataclasses import dataclass
from typing import List, Optional

import globals as app_globals
from globals import USER_ROLE
from helpers.BookingController import calculateExpireBookingToken
from helpers.DatetimeHelper import now
from helpers.EmailController import mail_local_sender, render_page
from helpers.ReminderConsentController import get_reminder_settings, normalize_email
from helpers.security import generateTokens
from models.booking import BookingModel
from models.local import LocalModel
from models.smtp_settings import SmtpSettingsModel

PLACEHOLDER_TOKEN = 'PREVIEW-TOKEN'
BAR_WIDTH = 20

# nombre corto -> fichero de la página (los mismos de globals.py, configurables por entorno)
PAGES = {
    'confirmation': lambda: app_globals.EMAIL_CONFIRMATION_PAGE,
    'confirmed': lambda: app_globals.EMAIL_CONFIRMED_PAGE,
    'cancelled': lambda: app_globals.EMAIL_CANCELLED_PAGE,
    'updated': lambda: app_globals.EMAIL_UPDATED_PAGE,
    'reminder': lambda: app_globals.EMAIL_REMINDER_PAGE,
}


class PreviewError(Exception):
    """Error de uso (reserva inexistente, destino no válido...): se muestra tal cual y el script sale con código 1."""


@dataclass
class QuotaLine:
    """Uso de un proveedor en un periodo: `limit` es `None` si no tiene tope."""
    label: str
    used: int
    limit: Optional[int]
    resets: Optional[datetime.datetime]


@dataclass
class ProviderQuota:
    name: str
    host: str
    priority: int
    day: QuotaLine
    month: QuotaLine


def mask_email(email) -> str:
    """`ana.perez@gmail.com` -> `a***@gmail.com` (el resumen se copia y se pega; no hace falta enseñar el correo del cliente)."""
    email = (email or '').strip()
    local, _, domain = email.partition('@')
    if not local or not domain:
        return '(sin correo)'
    return f'{local[0]}***@{domain}'


def quota_bar(used: int, limit: Optional[int], width: int = BAR_WIDTH) -> str:
    """`[██████░░░░░░░░░░░░░░] 30% (3.000/10.000)`; sin tope, `[sin límite] (3.000 enviados)`."""
    if not limit:
        return f'[sin límite] ({_n(used)} enviados)'
    ratio = max(0.0, min(1.0, used / limit))
    filled = round(ratio * width)
    if used > 0 and filled == 0:
        filled = 1  # un uso pequeño no debe verse como cero
    return f"[{'█' * filled}{'░' * (width - filled)}] {round(used * 100 / limit)}% ({_n(used)}/{_n(limit)})"


def _n(value: int) -> str:
    return f'{value:,}'.replace(',', '.')


def _line(label, used, limit, reset, moment) -> QuotaLine:
    # Si el reinicio ya pasó, el contador guardado está caducado: el próximo envío lo pone a cero, así que se muestra cero.
    expired = bool(limit) and reset is not None and reset <= moment
    return QuotaLine(label=label, used=0 if expired else (used or 0), limit=limit or None, resets=None if expired else reset)


def provider_quotas(local_settings, moment: datetime.datetime) -> List[ProviderQuota]:
    """Cuota de día y mes de cada proveedor SMTP del local, por orden de prioridad. `moment`: hora local naive."""
    quotas = []
    for smtp in local_settings.smtp_settings.order_by(SmtpSettingsModel.priority).all():
        quotas.append(ProviderQuota(
            name=smtp.name, host=smtp.host, priority=smtp.priority,
            day=_line('día', smtp.send_per_day, smtp.max_send_per_day, smtp.reset_send_per_day, moment),
            month=_line('mes', smtp.send_per_month, smtp.max_send_per_month, smtp.reset_send_per_month, moment)))
    return quotas


def describe_template(page, template_path: Optional[str], text: Optional[str], local_id) -> str:
    if template_path is not None:
        digest = hashlib.md5(text.encode('utf-8')).hexdigest()[:8]
        return f'fichero local {template_path} ({len(text.encode("utf-8"))} bytes, md5 {digest})'
    return f'la desplegada en este servidor: public/{local_id}/pages/{page}'


def build_summary(*, booking, local, to, template, provider, quotas, sent, dry_run, real_links, subject) -> str:
    """Resumen final como texto (sin colores: se ve igual en el terminal, en un log y en `docker exec`)."""
    services = ', '.join(s.name for s in booking.services) or '(sin servicios)'
    worker = booking.worker.name + (f' {booking.worker.last_name}' if booking.worker.last_name else '')
    status = booking.status.status if getattr(booking, 'status', None) is not None else '?'
    if dry_run:
        outcome = 'SIMULACIÓN: no se ha enviado nada ni se ha gastado cuota'
    else:
        outcome = 'ENVIADO' if sent else 'NO SE HA PODIDO ENVIAR (ver el log; todos los proveedores fallaron o no tienen cuota)'
    lines = [
        '', '=' * 72, f'Vista previa del correo: {outcome}', '=' * 72,
        'Reserva',
        f'  id:        {booking.id}   (estado {status})',
        f'  local:     {local.name}',
        f'  cita:      {booking.datetime_init:%d/%m/%Y %H:%M}   {services}   con {worker}   ({booking.total_price} €)',
        f'  cliente:   {booking.client_name}   <{mask_email(booking.client_email)}>   (no recibe nada: es solo para los datos)',
        'Envío',
        f'  destino:   {to}',
        f'  asunto:    {subject}',
        f'  plantilla: {template}',
        f'  enlaces:   {"reales (con un token de la reserva)" if real_links else "de relleno (los botones no funcionan)"}',
        f'  proveedor: {_provider_text(provider, dry_run)}',
        'Cuota de los proveedores' + ('' if dry_run else ' (ya con este envío)'),
    ]
    if not quotas:
        lines.append('  (el local no tiene proveedores SMTP)')
    for q in quotas:
        mark = '→' if provider is not None and q.name == provider.name else ' '
        lines.append(f' {mark} {q.priority}. {q.name} ({q.host})')
        for line in (q.day, q.month):
            reset = f'   se reinicia {line.resets:%d/%m %H:%M}' if line.resets else ''
            lines.append(f'      {line.label:<4} {quota_bar(line.used, line.limit)}{reset}')
    lines.append('=' * 72)
    return '\n'.join(lines)


def _provider_text(provider, dry_run) -> str:
    if dry_run:
        return '(simulación: no se ha enviado)'
    if provider is None:
        return '(ninguno)'
    return f'{provider.name} ({provider.host}:{provider.port}, remitente {provider.mail})'


def run_preview(booking_id, to, page='reminder', template_path=None, real_links=False, dry_run=False, save_html=None) -> str:
    """Renderiza y (salvo `dry_run`) envía la vista previa. Devuelve el resumen. Lanza `PreviewError` si el uso no es válido.

    Debe llamarse dentro de un contexto de app de Flask.
    """
    destination = normalize_email(to)
    if destination is None:
        raise PreviewError(f'--to no parece un correo: {to!r}')
    if page not in PAGES:
        raise PreviewError(f'--page debe ser una de: {", ".join(PAGES)}')

    booking = BookingModel.query.get(booking_id)
    if booking is None:
        raise PreviewError(f'No existe la reserva {booking_id}')
    local = LocalModel.query.get(booking.local_id)
    local_settings = local.local_settings if local else None
    if local_settings is None:
        raise PreviewError('El local de la reserva no tiene ajustes (local_settings)')

    text = None
    if template_path is not None:
        try:
            with open(template_path, encoding='utf-8') as handle:
                text = handle.read()
        except OSError as e:
            raise PreviewError(f'No se pudo leer la plantilla {template_path}: {e}')

    reminder_settings = get_reminder_settings(local.id)
    unsubscribe_link = (reminder_settings.unsubscribe_link if reminder_settings else None) or ''

    token = PLACEHOLDER_TOKEN
    if real_links:
        token = generateTokens(booking.id, local.id, refresh_token=True,
                               expire_refresh=calculateExpireBookingToken(booking.datetime_end, local.location),
                               user_role=USER_ROLE)

    page_name = PAGES[page]()
    rendered = render_page(local, local_settings, booking, token, page_name, unsubscribe_link=unsubscribe_link, template_text=text)
    if not rendered:
        raise PreviewError(f'No se pudo renderizar la página {page_name} (¿existe en este servidor? ver el log)')
    body, subject = rendered

    if save_html:
        try:
            with open(save_html, 'w', encoding='utf-8') as handle:
                handle.write(body)
        except OSError as e:
            raise PreviewError(f'No se pudo guardar el HTML en {save_html}: {e}')

    used = []
    sent = False
    if not dry_run:
        sent = mail_local_sender(local_settings, destination, subject, body, 'html', local.name,
                                 location_local=local.location, on_provider=used.append)
    provider = used[0] if used else None

    moment = now(local.location).replace(tzinfo=None)
    return build_summary(
        booking=booking, local=local, to=destination, subject=subject, provider=provider, sent=sent, dry_run=dry_run,
        real_links=real_links, quotas=provider_quotas(local_settings, moment),
        template=describe_template(page_name, template_path, text, local.id))
