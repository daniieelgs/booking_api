"""Derechos de acceso y supresión (#223, #224): identidad verificada, búsqueda de los datos de una persona, informe y registro de solicitudes.

Principio de todo el módulo: los datos solo se entregan (o borran) por el **mismo canal que se indicó** y **solo los que coinciden con el identificador
verificado**. Las identidades no se unen sin prueba: otro correo u otro teléfono es otra solicitud, y un teléfono compartido (#172) no arrastra los datos de
quien lo comparte. Qué tablas y columnas hay en cada informe sale de `helpers/ClientDataMap.py` (única fuente); un test falla si una tabla exportable no tiene
aquí cómo localizar sus filas.

Nada de lo que se calcula aquí se escribe en disco: el ZIP se genera en memoria al descargarlo. El correo y el teléfono nunca se guardan: el registro de
solicitudes (`privacy_request`) lleva solo un HMAC del identificador y el hash del token del enlace.
"""
import csv
import datetime
import hashlib
import hmac
import io
import json
import secrets
import zipfile
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import func

import globals as g
from db import addAndCommit, commit
from helpers import ClientDataMap
from helpers.DatetimeHelper import naiveToAware, now
from helpers.ExcludedPhones import excluded_among
from helpers.PhoneHelper import normalize_phone
from helpers.PrivacyMask import mask_email, mask_phone
from helpers.Purge import _belongs_to_local
from helpers.ReminderConsentController import normalize_email
from globals import DONE_STATUS, log
from helpers.security import decrypt_str, encrypt_str
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.client import ClientModel
from models.excluded_phone import ExcludedPhoneModel
from models.local import LocalModel
from models.privacy_request import PrivacyRequestModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel

KIND_ACCESS, KIND_ERASURE = 'access', 'erasure'
LINK_COOLDOWN_MINUTES = 10  # no se envía otro enlace de la misma clase al mismo identificador mientras haya uno reciente: frena los reintentos y el correo masivo
CHANNEL_EMAIL, CHANNEL_PHONE, CHANNEL_ADMIN = 'email', 'phone', 'admin'
CHUNK = 500


class PrivacyConfigError(Exception):
    """Falta `PRIVACY_HMAC_KEY` o `PRIVACY_PAGE_URL`: no se registra ni se envía nada."""


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------------------------------------------------
# Identificador verificado
# --------------------------------------------------------------------------------------------------------------------

_ASCII_LOWER = {ord(c): ord(c.lower()) for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'}


def fold_email(raw) -> str:
    """Quita espacios y pasa a minúsculas **solo las letras ASCII**. No usa `str.lower()`: este pasa a ASCII algunos caracteres que no lo son (el signo Kelvin `K` da
    `k`), y con ellos se podría hacer pasar un correo por otro. La igualdad con esta función es la prueba de identidad, nunca la colación de la BD."""
    return (raw or '').strip().translate(_ASCII_LOWER)


def normalize_identifier(email=None, phone=None) -> Tuple[str, str]:
    """`(canal, valor normalizado)`. Exactamente uno de los dos; `ValueError` si falta, sobra o no es utilizable."""
    if bool(email) == bool(phone):
        raise ValueError('Indica un correo o un teléfono, no ambos ni ninguno.')
    if email:
        if not normalize_email(email):
            raise ValueError('El correo no es válido.')
        return CHANNEL_EMAIL, fold_email(email)
    value = normalize_phone(phone)
    if not value:
        raise ValueError('El teléfono no es un móvil utilizable.')
    return CHANNEL_PHONE, value


def identifier_hmac(local_id: str, channel: str, value: str) -> str:
    """HMAC-SHA256 del identificador acotado al local y al canal. Es lo único del identificador que se guarda."""
    if not g.PRIVACY_HMAC_KEY:
        raise PrivacyConfigError('PRIVACY_HMAC_KEY no está configurada.')
    message = f'{local_id}\x1f{channel}\x1f{value}'.encode('utf-8')
    return hmac.new(g.PRIVACY_HMAC_KEY.encode('utf-8'), message, hashlib.sha256).hexdigest()


def _chunks(values: Iterable, size: int = CHUNK):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i:i + size]


# --------------------------------------------------------------------------------------------------------------------
# Quién es la persona: qué filas son suyas
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class Subject:
    local_id: str
    channel: str
    value: str
    booking_ids: List[int] = field(default_factory=list)
    client_ids: Set[int] = field(default_factory=set)            # clientes enlazados desde sus reservas
    exclusive_client_ids: Set[int] = field(default_factory=set)  # los que no tienen ninguna reserva de otra persona
    phones: Set[str] = field(default_factory=set)                # teléfonos que son solo suyos
    blocked_email_ids: List[int] = field(default_factory=list)
    phone_hint: Optional[str] = None                              # teléfono del formulario que pasó las comprobaciones (ver `_verified_phone_hint`)
    other_emails: List[str] = field(default_factory=list)         # correos de otras reservas con ese teléfono, **ya ocultos a medias**

    def has_data(self) -> bool:
        return bool(self.booking_ids or self.blocked_email_ids or self.exclusive_client_ids)


def _verified_phone_hint(subject: Subject, raw_phone) -> Optional[str]:
    """El teléfono que la persona escribió en el formulario solo se tiene en cuenta si **todas** estas se cumplen; si no, se ignora sin avisar, como si no lo hubiera puesto:
    es un móvil utilizable, no está en la lista de teléfonos excluidos del local (números de prueba, de relleno o del propio salón, compartidos por muchas personas) y consta
    en una reserva **ya pasada y en estado Hecha** de ese mismo correo. Sin esa última condición cualquiera podría escribir el teléfono de otra persona; con ella, tendría
    que haber ocupado antes un hueco real con él. Mientras el teléfono no se verifique (WhatsApp, #132) este es el único vínculo que se exige."""
    phone = normalize_phone(raw_phone)
    if not phone or not subject.booking_ids or excluded_among(subject.local_id, [phone]):
        return None
    local = LocalModel.query.get(subject.local_id)
    done = StatusModel.query.filter_by(status=DONE_STATUS).first()
    if local is None or done is None:
        return None
    current = now(local.location)
    for chunk in _chunks(subject.booking_ids):
        for tlf, end in (BookingModel.query.with_entities(BookingModel.client_tlf, BookingModel.datetime_end)
                         .filter(BookingModel.id.in_(chunk), BookingModel.status_id == done.id).all()):
            if normalize_phone(tlf) == phone and naiveToAware(end, local.location) < current:
                return phone
    return None


def _other_emails(subject: Subject, phone: str) -> List[str]:
    """Correos distintos del verificado que figuran en reservas con ese teléfono, ocultos a medias y sin repetir. Solo eso: ni fechas, ni servicios, ni nombres."""
    ids: Set[int] = set()
    client = ClientModel.query.filter_by(local_id=subject.local_id, phone_norm=phone).first()
    if client:
        ids |= {i for (i,) in BookingModel.query.with_entities(BookingModel.id).filter(BookingModel.client_id == client.id, _belongs_to_local(subject.local_id)).all()}
    legacy = (BookingModel.query.with_entities(BookingModel.id, BookingModel.client_tlf)
              .filter(BookingModel.client_id.is_(None), BookingModel.client_tlf.isnot(None), _belongs_to_local(subject.local_id)).all())
    ids |= {i for i, tlf in legacy if normalize_phone(tlf) == phone}
    emails: Set[str] = set()
    for chunk in _chunks(ids):
        emails |= {fold_email(e) for (e,) in BookingModel.query.with_entities(BookingModel.client_email).filter(BookingModel.id.in_(chunk)).all() if e}
    emails.discard(subject.value)
    emails.discard('')
    return sorted({mask_email(e) for e in emails})


def find_subject(local_id: str, channel: str, value: str, phone_hint=None) -> Subject:
    """Filas que coinciden con el identificador verificado, y solo ellas. Una consulta de solo lectura. `phone_hint` es el teléfono opcional del formulario de acceso
    (solo canal correo): si pasa `_verified_phone_hint`, el informe lo muestra completo y añade los correos ocultos de otras reservas con él."""
    subject = Subject(local_id, channel, value)
    if channel == CHANNEL_EMAIL:
        # La consulta SQL solo preselecciona (la colación de la BD puede ignorar acentos o mayúsculas); la igualdad exacta se comprueba aquí.
        rows = [r for r in (BookingModel.query.with_entities(BookingModel.id, BookingModel.client_id, BookingModel.client_email)
                            .filter(func.lower(func.trim(BookingModel.client_email)) == value, _belongs_to_local(local_id)).all())
                if fold_email(r[2]) == value]
        subject.booking_ids = [r[0] for r in rows]
        subject.client_ids = {r[1] for r in rows if r[1]}
        subject.blocked_email_ids = [i for i, stored in BlockedEmailModel.query.with_entities(BlockedEmailModel.id, BlockedEmailModel.email_norm)
                                     .filter_by(local_id=local_id, email_norm=value).all() if fold_email(stored) == value]
        mine = set(subject.booking_ids)
        shared: Set[int] = set()
        for chunk in _chunks(subject.client_ids):
            others = BookingModel.query.with_entities(BookingModel.client_id, BookingModel.id).filter(BookingModel.client_id.in_(chunk)).all()
            shared |= {client for client, booking in others if booking not in mine}
        subject.exclusive_client_ids = subject.client_ids - shared
        for chunk in _chunks(subject.exclusive_client_ids):
            subject.phones |= {p for (p,) in ClientModel.query.with_entities(ClientModel.phone_norm).filter(ClientModel.id.in_(chunk)).all()}
        if phone_hint:
            subject.phone_hint = _verified_phone_hint(subject, phone_hint)
            if subject.phone_hint:
                subject.other_emails = _other_emails(subject, subject.phone_hint)
        return subject

    client = ClientModel.query.filter_by(local_id=local_id, phone_norm=value).first()
    ids: Set[int] = set()
    if client:
        subject.client_ids = subject.exclusive_client_ids = {client.id}
        ids |= {i for (i,) in BookingModel.query.with_entities(BookingModel.id).filter(BookingModel.client_id == client.id, _belongs_to_local(local_id)).all()}
    legacy = (BookingModel.query.with_entities(BookingModel.id, BookingModel.client_tlf)
              .filter(BookingModel.client_id.is_(None), BookingModel.client_tlf.isnot(None), _belongs_to_local(local_id)).all())
    ids |= {i for i, tlf in legacy if normalize_phone(tlf) == value}
    subject.booking_ids = sorted(ids)
    subject.phones = {value}
    return subject


# --------------------------------------------------------------------------------------------------------------------
# Informe: una función por tabla del mapa de datos
# --------------------------------------------------------------------------------------------------------------------

def _plain(value):
    return value.isoformat(sep=' ') if isinstance(value, (datetime.datetime, datetime.date)) else value


def _rows(model, columns: Iterable[str], where) -> List[dict]:
    columns = list(columns)
    query = model.query.with_entities(*[getattr(model, c) for c in columns]).filter(where)
    return [{c: _plain(v) for c, v in zip(columns, row)} for row in query.order_by(getattr(model, columns[0])).all()]


def _by_ids(model, column, ids, columns) -> List[dict]:
    out: List[dict] = []
    for chunk in _chunks(ids):
        out += _rows(model, columns, getattr(model, column).in_(chunk))
    return out


def _booking(subject: Subject, columns) -> List[dict]:
    rows = _by_ids(BookingModel, 'id', subject.booking_ids, ['id', *columns])
    statuses = {i: s for i, s in StatusModel.query.with_entities(StatusModel.id, StatusModel.status).all()}
    status_by_booking = {}
    for chunk in _chunks(subject.booking_ids):
        status_by_booking.update({i: statuses.get(s) for i, s in BookingModel.query.with_entities(BookingModel.id, BookingModel.status_id).filter(BookingModel.id.in_(chunk)).all()})
    services = _services_by_booking(subject.booking_ids)
    for row in rows:
        row['status'] = status_by_booking.get(row['id'])
        row['services'] = services.get(row['id'], [])
    return rows


def _services_by_booking(booking_ids) -> Dict[int, List[str]]:
    out: Dict[int, List[str]] = {}
    for chunk in _chunks(booking_ids):
        for booking_id, name in (ServiceBookingModel.query.join(ServiceModel, ServiceModel.id == ServiceBookingModel.service_id)
                                 .with_entities(ServiceBookingModel.booking_id, ServiceModel.name).filter(ServiceBookingModel.booking_id.in_(chunk)).all()):
            out.setdefault(booking_id, []).append(name)
    return out


def _by_booking(model):
    return lambda subject, columns: _by_ids(model, 'booking_id', subject.booking_ids, ['id', *columns])


def _service_booking(subject: Subject, columns) -> List[dict]:
    return _by_ids(ServiceBookingModel, 'booking_id', subject.booking_ids, ['booking_id', *columns])


def _client(subject: Subject, columns) -> List[dict]:
    return _by_ids(ClientModel, 'id', subject.exclusive_client_ids, ['id', *columns])


def _enrollment(subject: Subject, columns) -> List[dict]:
    return _by_ids(ReminderEnrollmentModel, 'client_id', subject.exclusive_client_ids, ['id', *columns])


def _blocked_email(subject: Subject, columns) -> List[dict]:
    return _by_ids(BlockedEmailModel, 'id', subject.blocked_email_ids, ['id', *columns])


def _by_phone(model):
    def rows(subject: Subject, columns) -> List[dict]:
        if not subject.phones:
            return []
        return _rows(model, ['id', *columns], (model.local_id == subject.local_id) & model.phone_norm.in_(subject.phones))
    return rows


# tabla del mapa de datos -> cómo localiza sus filas para esta persona. Un test comprueba que cubre todas las tablas exportables.
RESOLVERS = {
    'booking': _booking,
    'client': _client,
    'reminder_enrollment': _enrollment,
    'reminder_consent': _by_booking(ReminderConsentModel),
    'reminder': _by_booking(ReminderModel),
    'service_booking': _service_booking,
    'blocked_email': _blocked_email,
    'blocked_phone': _by_phone(BlockedPhoneModel),
    'local_reminder_excluded_phone': _by_phone(ExcludedPhoneModel),
}


PHONE_COLUMNS = ('client_tlf', 'phone_norm')


def _mask_phones(report: Dict[str, List[dict]], keep: Optional[str]):
    """Oculta a medias todo teléfono del informe salvo el que la persona escribió (`keep`, ya normalizado): de ese solo se devuelve lo que ella misma tecleó."""
    for rows in report.values():
        for row in rows:
            for column in PHONE_COLUMNS:
                value = row.get(column)
                if value is not None and not (keep is not None and normalize_phone(value) == keep):
                    row[column] = mask_phone(value)


def build_report(subject: Subject, mask_phones: bool = False) -> Dict[str, List[dict]]:
    """`{tabla: [filas]}` con las columnas de `export` del mapa de datos, solo las filas de esta persona. `mask_phones` (informe público) oculta los teléfonos a medias,
    salvo el verificado del formulario; el del administrador, que ya identificó a la persona por otra vía, va completo."""
    report: Dict[str, List[dict]] = {}
    for entry in ClientDataMap.exportable():
        report[entry.table] = RESOLVERS[entry.table](subject, entry.export)
    if mask_phones:
        _mask_phones(report, subject.phone_hint)
    return report


# --------------------------------------------------------------------------------------------------------------------
# ZIP en memoria
# --------------------------------------------------------------------------------------------------------------------

_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


def _csv_cell(value):
    """Un nombre o comentario lo escribe un tercero: si empieza como una fórmula, una hoja de cálculo la ejecutaría al abrir el CSV."""
    if isinstance(value, list):
        value = '; '.join(str(v) for v in value)
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return '' if value is None else value


def _csv(rows: List[dict]) -> str:
    if not rows:
        return ''
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()), lineterminator='\r\n')
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _csv_cell(v) for k, v in row.items()})
    return out.getvalue()


def _readable(subject: Subject, report: Dict[str, List[dict]], controller: str, contact: str, mask_phones: bool = False) -> str:
    counts = '\n'.join(f'  - {entry.description} ({len(report.get(entry.table, []))} registro(s); fichero {entry.table}.csv)' for entry in ClientDataMap.exportable())
    identifier = 'correo electrónico' if subject.channel == CHANNEL_EMAIL else 'teléfono'
    notes = ''
    if mask_phones:
        notes += ('\nPor seguridad, los teléfonos aparecen con la mayor parte de sus cifras ocultas (primer dígito y dos últimos)'
                  + (', salvo el que indicaste en el formulario.' if subject.phone_hint else '. Si quieres verlo completo, pide el informe indicando ese teléfono.') + '\n')
    if subject.phone_hint and subject.other_emails:
        notes += (f'\nOTROS CORREOS CON TU TELÉFONO\nEl teléfono {subject.phone_hint} figura también en reservas hechas con estos correos (ocultos a medias; no se muestra nada más de ellas):\n'
                  + '\n'.join(f'  - {e}' for e in subject.other_emails)
                  + '\nPara ver los datos de esas reservas, pide el informe con cada uno de esos correos: solo se entregan a quien controla el buzón.\n')
    return f'''INFORME DE DATOS PERSONALES (derecho de acceso, art. 15 RGPD)

Responsable del tratamiento: {controller}{(' · contacto: ' + contact) if contact else ''}
Generado el {utcnow().strftime('%d/%m/%Y %H:%M')} UTC para el {identifier} que verificaste con el enlace que recibiste.
Solo incluye los datos asociados a ese {identifier}. Si reservaste con otro correo u otro teléfono, pide otro informe por separado:
no unimos identidades sin una prueba.
{notes}
QUÉ DATOS HAY
{counts}

PARA QUÉ Y CON QUÉ BASE LEGAL
  - Gestionar tu reserva y enviarte sus correos (confirmación, cambios, cancelación): ejecución del servicio que pediste (art. 6.1.b).
  - Recordatorio de la cita por correo: ejecución del servicio o interés legítimo (art. 6.1.b o 6.1.f); la casilla de la reserva recoge si prefieres no recibirlos.
  - Reconocerte como cliente y elaborar estadísticas del negocio (sin tu nombre, correo ni teléfono): interés legítimo (art. 6.1.f).
  - Seguridad y funcionamiento del servicio (registros técnicos): interés legítimo (art. 6.1.f).

CUÁNTO TIEMPO SE CONSERVAN
  - La reserva, con tu nombre, correo, teléfono y comentario: 18 meses desde la cita.
  - Tu ficha de cliente: mientras estés activo, y se borra tras 24 meses sin actividad o cuando lo pidas.
  - Estadísticas del negocio: sin nombre, correo ni teléfono; solo una referencia numérica a tu ficha mientras exista.
  - Registros técnicos (incluida la IP): 90 días. Copias de seguridad cifradas: 35 días.
  - Tu baja de recordatorios se conserva mientras dure, para no volver a escribirte.

QUIÉN MÁS LOS TRATA (encargados)
  Proveedores de alojamiento y de envío de correo que actúan por cuenta del responsable, con contrato de encargo de tratamiento.

TUS DERECHOS
  Puedes pedir la supresión de tus datos, rectificarlos, oponerte o limitar su uso escribiendo a {contact or 'el responsable'}; y reclamar ante la Agencia
  Española de Protección de Datos (www.aepd.es) si no quedas conforme.

Los datos completos, en formato legible por máquina, están en datos.json y en un CSV por tabla.
'''


OTHER_EMAILS_KEY = 'otros_correos_con_tu_telefono'


def report_zip(subject: Subject, controller: str, contact: str = '', mask_phones: bool = False) -> bytes:
    """El ZIP con el informe, en memoria: no se escribe ningún fichero con datos personales en disco."""
    report = build_report(subject, mask_phones=mask_phones)
    if subject.phone_hint and subject.other_emails:
        report[OTHER_EMAILS_KEY] = [{'telefono': subject.phone_hint, 'correo': email} for email in subject.other_emails]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('informe.txt', _readable(subject, report, controller, contact, mask_phones))
        archive.writestr('datos.json', json.dumps(report, ensure_ascii=False, indent=2, default=str))
        for table, rows in report.items():
            if rows:
                archive.writestr(f'{table}.csv', '﻿' + _csv(rows))
    return buffer.getvalue()


# --------------------------------------------------------------------------------------------------------------------
# Enlaces de un solo uso y registro de solicitudes
# --------------------------------------------------------------------------------------------------------------------

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def register_request(local_id: str, kind: str, channel: str, value: str, status: str, with_link: bool = False,
                     admin_token_id: Optional[int] = None, phone: Optional[str] = None) -> Tuple[PrivacyRequestModel, Optional[str]]:
    """Registra la solicitud. Con `with_link` crea además el token (256 bits) y devuelve su texto, que solo existe aquí y en el correo. `phone` (el teléfono verificado del
    formulario de acceso) se guarda **cifrado** y solo mientras el enlace esté vivo, igual que el identificador."""
    now = utcnow()
    token = secrets.token_urlsafe(32) if with_link else None
    row = PrivacyRequestModel(local_id=local_id, kind=kind, channel=channel, identifier_hmac=identifier_hmac(local_id, channel, value), status=status,
                              token_hash=_token_hash(token) if token else None, identifier_enc=encrypt_str(value).decode() if token else None,
                              phone_enc=encrypt_str(phone).decode() if token and phone else None, datetime_created=now,
                              datetime_expires=now + datetime.timedelta(hours=g.PRIVACY_LINK_TTL_HOURS) if token else None, admin_token_id=admin_token_id,
                              datetime_completed=now if status == 'completed' else None)
    addAndCommit(row)
    return row, token


def recent_link_exists(local_id: str, kind: str, channel: str, value: str) -> bool:
    """¿Hay ya un enlace enviado hace menos de `LINK_COOLDOWN_MINUTES` para este identificador? Entonces no se manda otro (reintentos de la tarea, peticiones repetidas)."""
    since = utcnow() - datetime.timedelta(minutes=LINK_COOLDOWN_MINUTES)
    return PrivacyRequestModel.query.filter(PrivacyRequestModel.local_id == local_id, PrivacyRequestModel.kind == kind, PrivacyRequestModel.status == 'sent',
                                            PrivacyRequestModel.identifier_hmac == identifier_hmac(local_id, channel, value),
                                            PrivacyRequestModel.datetime_created > since).count() > 0


def sent_links_today(local_id: str, kind: str, channel: str, value: str) -> int:
    since = utcnow() - datetime.timedelta(hours=24)
    return PrivacyRequestModel.query.filter(PrivacyRequestModel.local_id == local_id, PrivacyRequestModel.kind == kind, PrivacyRequestModel.status.in_(('sent', 'completed')),
                                            PrivacyRequestModel.channel == channel, PrivacyRequestModel.identifier_hmac == identifier_hmac(local_id, channel, value),
                                            PrivacyRequestModel.datetime_created > since).count()


def _live_link(token: str, kind: Optional[str] = None):
    query = PrivacyRequestModel.query.filter(PrivacyRequestModel.token_hash == _token_hash(token), PrivacyRequestModel.status == 'sent',
                                             PrivacyRequestModel.datetime_expires > utcnow())
    if kind:
        query = query.filter(PrivacyRequestModel.kind == kind)
    return query


def peek_link(token: str) -> Optional[PrivacyRequestModel]:
    """La solicitud de un enlace vigente, **sin consumirlo** (abrir el enlace o un escáner de correo no lo gasta)."""
    return _live_link(token).first() if token else None


def consume_link(token: str, kind: str) -> Optional[Tuple[PrivacyRequestModel, str]]:
    """Consume el enlace de forma atómica: de dos peticiones simultáneas, solo una lo consigue. Devuelve `(solicitud, identificador)` o `None`; tras esto el
    enlace y el identificador cifrado ya no existen en la BD."""
    if not token:
        return None
    request = _live_link(token, kind).first()
    if request is None or not request.identifier_enc:
        return None
    try:
        value = decrypt_str(request.identifier_enc.encode())
        phone = decrypt_str(request.phone_enc.encode()) if request.phone_enc else None
    except Exception as e:  # `CRYPTO_KEY` cambiada: el enlace ya no se puede atender, pero no debe dar un 500
        log('A privacy link could not be decrypted (was CRYPTO_KEY rotated?).', level='ERROR', event='privacy.link_unreadable', request_id=request.id, error=e)
        return None
    claimed = (PrivacyRequestModel.query.filter(PrivacyRequestModel.id == request.id, PrivacyRequestModel.token_hash == _token_hash(token))
               .update({'token_hash': None, 'identifier_enc': None, 'phone_enc': None, 'status': 'completed', 'datetime_completed': utcnow()}, synchronize_session=False))
    commit()
    if claimed != 1:
        return None
    consumed = PrivacyRequestModel.query.get(request.id)
    consumed.phone_hint = phone  # atributo de memoria (no es una columna): el teléfono del formulario, para este uso y nada más
    return consumed, value


def release_link(request: PrivacyRequestModel, token: str, value: str, phone: Optional[str] = None):
    """Si lo que se hizo tras consumir el enlace falló, se devuelve a su estado para que la persona pueda reintentar (hasta su caducidad)."""
    PrivacyRequestModel.query.filter(PrivacyRequestModel.id == request.id).update(
        {'token_hash': _token_hash(token), 'identifier_enc': encrypt_str(value).decode(), 'phone_enc': encrypt_str(phone).decode() if phone else None, 'status': 'sent',
         'datetime_completed': None}, synchronize_session=False)
    commit()
