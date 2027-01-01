"""Buscador de clientes del backoffice (#267).

Dos preguntas, dos funciones: `search` ("¿quién es?": una página de clientes resumidos) y `history` ("¿qué ha hecho?": las reservas de un cliente, paginadas). Las dos
reciben el **ámbito** (`scope_worker_ids`): la dueña ve a todo el personal del local; un peluquero, solo sus propias reservas, y por eso solo los clientes con reservas suyas
y solo los datos (correo, teléfono, contadores) que salen de ellas.

Por qué así, y no `ILIKE '%texto%'` sobre `booking` como `GET /booking/all`:
- Nunca se recorre `booking` entero: nombre y correo se buscan solo en el índice cubriente `ix_booking_worker_search` (con `worker_id` primero, los peluqueros del local) y el teléfono en
  `client.phone_norm` (índice único `uq_client_local_phone`, con `local_id` primero). El trabajo crece con las reservas **de ese local**, no con las de todos.
- El teléfono se busca en `client.phone_norm` (por prefijo o final); el correo, por prefijo; el nombre, por prefijo de palabra. Los comodines que escriba la persona se escapan.
- La respuesta es un resumen por cliente (no reservas completas), con paginación por cursor (no por `OFFSET`) y tope de resultados.
- Nada del texto buscado va a los logs.
"""
import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import and_, func, or_, select

from db import db
from globals import CONFIRMED_STATUS, DONE_STATUS, PENDING_STATUS
from helpers.DatetimeHelper import now
from models.booking import BookingModel
from models.client import ClientModel
from models.local import LocalModel
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel

MIN_QUERY_LENGTH = 3
MAX_QUERY_LENGTH = 70
MAX_TOKENS = 5           # palabras de un nombre que se combinan con AND; más no tiene sentido y encarece la consulta
DEFAULT_LIMIT, MAX_LIMIT = 20, 50

FIELD_NAME, FIELD_EMAIL, FIELD_PHONE = 'name', 'email', 'phone'
_PHONE_TEXT = re.compile(r'^[\d\s+\-.()]+$')
_COUNTRY_CODE = '34'  # el mismo que `helpers/PhoneHelper.py`: los números se guardan como 34XXXXXXXXX


class InvalidCursor(ValueError):
    """El cursor no lo ha generado este endpoint (o está manipulado)."""


# --------------------------------------------------------------------------------------------------------------------
# Qué se busca
# --------------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Query:
    text: str
    kind: str                       # `name` | `email` | `phone`
    tokens: Tuple[str, ...] = ()    # nombre: palabras
    digits: str = ''                # teléfono: solo cifras


def parse_query(raw: str) -> Query:
    """Clasifica el texto: con `@`, un correo (prefijo); solo cifras y separadores, un teléfono; el resto, un nombre (y, si es una sola palabra, también el principio de un correo).
    `ValueError` si es demasiado corto o largo: el endpoint lo convierte en `422`."""
    text = ' '.join((raw or '').split())
    if len(text) < MIN_QUERY_LENGTH:
        raise ValueError(f'La búsqueda necesita al menos {MIN_QUERY_LENGTH} caracteres.')
    if len(text) > MAX_QUERY_LENGTH:
        raise ValueError(f'La búsqueda admite como máximo {MAX_QUERY_LENGTH} caracteres.')
    if '@' in text:
        return Query(text, FIELD_EMAIL)
    if _PHONE_TEXT.match(text):
        digits = re.sub(r'\D', '', text)
        if len(digits) < MIN_QUERY_LENGTH:
            raise ValueError(f'Un teléfono necesita al menos {MIN_QUERY_LENGTH} cifras.')
        return Query(text, FIELD_PHONE, digits=digits)
    return Query(text, FIELD_NAME, tokens=tuple(text.split(' ')[:MAX_TOKENS]))


def _name_condition(tokens: Sequence[str]):
    """Cada palabra buscada debe ser el principio de alguna palabra del nombre (`Lopez` encuentra `Maria Lopez`; `ria` no encuentra `Maria`)."""
    column = BookingModel.client_name
    return and_(*[or_(column.startswith(token, autoescape=True), column.contains(' ' + token, autoescape=True)) for token in tokens])


def _phone_clients(local_id: str, digits: str):
    """Subconsulta con los clientes de ese local cuyo teléfono empieza o termina por lo escrito (con o sin el prefijo del país)."""
    column = ClientModel.phone_norm
    starts = [column.startswith(digits, autoescape=True)]
    if not digits.startswith(_COUNTRY_CODE):
        starts.append(column.startswith(_COUNTRY_CODE + digits, autoescape=True))
    return select(ClientModel.id).where(ClientModel.local_id == local_id, or_(*starts, column.endswith(digits, autoescape=True)))


def _match(query: Query, local_id: str):
    if query.kind == FIELD_PHONE:
        return BookingModel.client_id.in_(_phone_clients(local_id, query.digits))
    if query.kind == FIELD_EMAIL:
        return BookingModel.client_email.startswith(query.text, autoescape=True)
    condition = _name_condition(query.tokens)
    if len(query.tokens) == 1:  # una sola palabra también puede ser el principio de un correo (`maria` → `maria.lopez@...`)
        condition = or_(condition, BookingModel.client_email.startswith(query.text, autoescape=True))
    return condition


# --------------------------------------------------------------------------------------------------------------------
# Ámbito: qué reservas puede ver quien busca
# --------------------------------------------------------------------------------------------------------------------

def scope_worker_ids(local_id: str, worker_id: Optional[int] = None) -> List[int]:
    """Peluqueros cuyas reservas puede ver quien busca. La dueña (`worker_id=None`): todos los del local. Un peluquero: solo él, y solo si es de ese local."""
    rows = (WorkGroupWorkerModel.query.join(WorkGroupModel, WorkGroupModel.id == WorkGroupWorkerModel.work_group_id)
            .with_entities(WorkGroupWorkerModel.worker_id).filter(WorkGroupModel.local_id == local_id).distinct().all())
    ids = [r[0] for r in rows]
    return [worker_id] if worker_id is not None and worker_id in ids else ([] if worker_id is not None else ids)


# --------------------------------------------------------------------------------------------------------------------
# Cursor opaco (clave de ordenación: última visita y id)
# --------------------------------------------------------------------------------------------------------------------

def encode_cursor(when: datetime, ident: int) -> str:
    return base64.urlsafe_b64encode(json.dumps([when.isoformat(), ident]).encode()).decode().rstrip('=')


def decode_cursor(cursor: Optional[str]) -> Optional[Tuple[datetime, int]]:
    if not cursor:
        return None
    try:
        when, ident = json.loads(base64.urlsafe_b64decode(cursor + '=' * (-len(cursor) % 4)))
        if not isinstance(ident, int) or isinstance(ident, bool) or not 0 <= ident < 2 ** 63:  # un entero enorme haría fallar al driver (500 en vez de 422)
            raise ValueError
        return datetime.fromisoformat(when), ident
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError):
        raise InvalidCursor('El cursor no es válido.')


# --------------------------------------------------------------------------------------------------------------------
# Resumen por cliente
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class ClientSummary:
    client_id: int
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    visits: int = 0
    last_booking: Optional[dict] = None
    next_booking: Optional[dict] = None
    last_seen: Optional[datetime] = field(default=None, repr=False)

    def as_dict(self) -> dict:
        return {'client_id': self.client_id, 'name': self.name, 'email': self.email, 'phone': self.phone, 'visits': self.visits,
                'last_booking': self.last_booking, 'next_booking': self.next_booking}


@dataclass
class SearchPage:
    clients: List[ClientSummary]
    next_cursor: Optional[str]
    field: str


def _local_now(local_id: str) -> datetime:
    """Hora de pared actual en la zona del local, sin zona (como se guardan las fechas de `booking`)."""
    row = LocalModel.query.with_entities(LocalModel.location).filter(LocalModel.id == local_id).first()  # solo la zona horaria: la entidad entera arrastra relaciones
    return now(row[0] if row else 'Europe/Madrid').replace(tzinfo=None)


def _statuses() -> Dict[int, str]:
    return {i: s for i, s in StatusModel.query.with_entities(StatusModel.id, StatusModel.status).all()}


def _summaries(client_ids: Sequence[int], workers: Sequence[int], local_now: datetime) -> Dict[int, ClientSummary]:
    """Resumen de esos clientes sobre **las reservas del ámbito**: visitas (Hechas, o confirmadas y ya pasadas, que es cuando el sistema las da por hechas), la última
    visita, la próxima reserva, y el nombre, correo y teléfono de la reserva más reciente que creó."""
    out = {i: ClientSummary(i) for i in client_ids}
    if not client_ids or not workers:
        return out
    statuses = _statuses()
    # Se filtra por `client_id` (índice `ix_booking_client_id`: unas pocas filas por cliente) y el ámbito se aplica aquí: con `worker_id IN (...)` en SQL el planificador puede
    # preferir recorrer las reservas de todo el local en vez de ir cliente a cliente.
    allowed = set(workers)
    rows = (BookingModel.query.with_entities(BookingModel.id, BookingModel.client_id, BookingModel.datetime_init, BookingModel.datetime_end, BookingModel.status_id,
                                             BookingModel.client_name, BookingModel.client_email, BookingModel.client_tlf, BookingModel.worker_id)
            .filter(BookingModel.client_id.in_(list(client_ids))).all())
    newest: Dict[int, int] = {}
    for booking_id, client_id, init, end, status_id, name, email, tlf, booking_worker in rows:
        if booking_worker not in allowed:
            continue
        summary, status = out[client_id], statuses.get(status_id)
        if booking_id > newest.get(client_id, 0):
            newest[client_id] = booking_id
            summary.name, summary.email, summary.phone = name, email, tlf
        if status == DONE_STATUS or (status in (CONFIRMED_STATUS, PENDING_STATUS) and end < local_now):
            summary.visits += 1
            if summary.last_booking is None or init > summary.last_booking['datetime_init']:
                summary.last_booking = {'id': booking_id, 'datetime_init': init}
        elif status in (CONFIRMED_STATUS, PENDING_STATUS) and init >= local_now:
            if summary.next_booking is None or init < summary.next_booking['datetime_init']:
                summary.next_booking = {'id': booking_id, 'datetime_init': init}
    return out


def search(local_id: str, worker_id: Optional[int], raw_query: str, limit: int = DEFAULT_LIMIT, cursor: Optional[str] = None) -> SearchPage:
    """Una página de clientes que coinciden, de la visita más reciente a la más antigua. `ValueError` (texto) e `InvalidCursor` los traduce el endpoint a `422`."""
    query = parse_query(raw_query)
    limit = max(1, min(int(limit), MAX_LIMIT))
    after = decode_cursor(cursor)
    workers = scope_worker_ids(local_id, worker_id)
    if not workers:
        return SearchPage([], None, query.kind)
    last_seen = func.max(BookingModel.datetime_init)
    # Sin `JOIN client`: el planificador lo haría empezar por la ficha de cada cliente y leer sus reservas fila a fila; así solo recorre el índice `ix_booking_worker_search`.
    found = (db.session.query(BookingModel.client_id, last_seen.label('last_seen'))
             .filter(BookingModel.client_id.isnot(None), BookingModel.worker_id.in_(workers), _match(query, local_id)).group_by(BookingModel.client_id))
    if after:
        when, ident = after
        found = found.having(or_(last_seen < when, and_(last_seen == when, BookingModel.client_id < ident)))
    rows = found.order_by(last_seen.desc(), BookingModel.client_id.desc()).limit(limit + 1).all()
    more, rows = len(rows) > limit, rows[:limit]
    # Un cliente de otro local nunca sale, aunque una reserva estuviera mal enlazada: se comprueba sobre los pocos resultados de la página.
    owned = {i for (i,) in ClientModel.query.with_entities(ClientModel.id).filter(ClientModel.id.in_([r[0] for r in rows]), ClientModel.local_id == local_id).all()} if rows else set()
    rows = [r for r in rows if r[0] in owned]
    summaries = _summaries([r[0] for r in rows], workers, _local_now(local_id))
    clients = []
    for client_id, seen in rows:
        summaries[client_id].last_seen = _as_datetime(seen)
        clients.append(summaries[client_id])
    token = encode_cursor(clients[-1].last_seen, clients[-1].client_id) if more and clients else None
    return SearchPage(clients, token, query.kind)


def _as_datetime(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))  # SQLite devuelve `max()` como texto


# --------------------------------------------------------------------------------------------------------------------
# Ficha de un cliente: resumen + historial paginado
# --------------------------------------------------------------------------------------------------------------------

@dataclass
class HistoryPage:
    summary: ClientSummary
    bookings: List[dict]
    next_cursor: Optional[str]


def client_in_scope(local_id: str, client_id: int, workers: Sequence[int]) -> Optional[str]:
    """`ok` si el cliente es de ese local y tiene al menos una reserva del ámbito; `other_scope` si es del local pero no tiene ninguna reserva de quien pregunta (para un peluquero,
    es el cliente de otro peluquero: 403); `None` si no existe para ese local (de otro local o inexistente: 404)."""
    client = ClientModel.query.get(client_id)
    if client is None or client.local_id != local_id:
        return None
    owners = {w for (w,) in BookingModel.query.with_entities(BookingModel.worker_id).filter(BookingModel.client_id == client_id).distinct().all()}
    return 'ok' if owners & set(workers) else 'other_scope'


def history(local_id: str, client_id: int, workers: Sequence[int], limit: int = DEFAULT_LIMIT, cursor: Optional[str] = None) -> HistoryPage:
    limit = max(1, min(int(limit), MAX_LIMIT))
    after = decode_cursor(cursor)
    local_now = _local_now(local_id)
    summary = _summaries([client_id], workers, local_now)[client_id]
    query = (BookingModel.query.filter(BookingModel.client_id == client_id, BookingModel.worker_id.in_(list(workers)))
             .order_by(BookingModel.datetime_init.desc(), BookingModel.id.desc()))
    if after:
        when, ident = after
        query = query.filter(or_(BookingModel.datetime_init < when, and_(BookingModel.datetime_init == when, BookingModel.id < ident)))
    page = query.limit(limit + 1).all()
    more, page = len(page) > limit, page[:limit]
    ids = [b.id for b in page]
    services: Dict[int, List[dict]] = {}
    if ids:
        for booking_id, service_id, name, price in (ServiceBookingModel.query.join(ServiceModel, ServiceModel.id == ServiceBookingModel.service_id)
                                                    .with_entities(ServiceBookingModel.booking_id, ServiceModel.id, ServiceModel.name,
                                                                   func.coalesce(ServiceBookingModel.price, ServiceModel.price))  # el precio al reservar (#340)
                                                    .filter(ServiceBookingModel.booking_id.in_(ids)).all()):
            services.setdefault(booking_id, []).append({'id': service_id, 'name': name, 'price': price})
    worker_names = {w.id: w for w in WorkerModel.query.filter(WorkerModel.id.in_({b.worker_id for b in page if b.worker_id})).all()} if page else {}
    bookings = [{'id': b.id, 'datetime_init': b.datetime_init, 'datetime_end': b.datetime_end, 'status': b.status.status,
                 'worker': {'id': b.worker_id, 'name': worker_names[b.worker_id].name, 'last_name': worker_names[b.worker_id].last_name} if b.worker_id in worker_names else None,
                 'services': services.get(b.id, []), 'total_price': round(sum(s['price'] for s in services.get(b.id, [])), 2)} for b in page]
    token = encode_cursor(page[-1].datetime_init, page[-1].id) if more and page else None
    return HistoryPage(summary, bookings, token)
