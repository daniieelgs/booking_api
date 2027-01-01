"""Mapa de datos del cliente (#218): qué tablas y columnas guardan datos de una persona que reserva y qué se hace con ellos.

Es la única fuente para las tareas que tocan datos de clientes, para que no diverjan al añadir tablas:

- la separación de los datos personales de la reserva a los 18 meses (#220),
- la exportación del derecho de acceso (#223),
- la supresión de un cliente (#224),
- el borrado de la ficha del cliente por inactividad (#226).

Cada tabla con datos de cliente tiene una `ClientDataEntry` con cómo se localizan sus filas (`locate`), qué columnas son personales
(`columns`), cuáles solo enlazan con una persona (`links`) y una regla por consumidor: `export` (qué se entrega) y `separation`,
`erase`, `inactivity` (qué se hace). Una regla `KEEP` o `NOT_APPLICABLE` explica por qué en `reason`; `pending=True` marca una decisión
que todavía no está tomada (la tarea que la toma la cambia).

Las tablas que tienen teléfono, correo o `client_id` pero **no** son datos de un cliente (el negocio, los empleados, los tokens) se
declaran en `NOT_CLIENT_DATA` con su motivo. `problems(metadata)` comprueba, mirando el metadata de SQLAlchemy, que ninguna tabla con
esas columnas quede sin clasificar y que el mapa sea coherente; el test `tests/unit/test_client_data_map.py` lo ejecuta, así que
**añadir una tabla con datos de cliente sin registrarla rompe el test**. Cómo se añade una tabla: `docs/client-data-map.md`.

Este módulo es solo declarativo: no ejecuta borrados ni exportaciones. Cuando existan las tablas del almacén
de datos (#221, #222), se añaden aquí sus entradas: las que lleven la referencia al cliente son datos seudónimos mientras el cliente exista.
"""
import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Iterable, List, Tuple

LOCAL_SCOPE = 'local_id'  # un cliente es de un local: toda localización por teléfono o correo va acotada por este campo


class Action(Enum):
    DELETE = 'delete'                # se borra la fila
    NULL_COLUMNS = 'null_columns'    # se vacían `columns` (la fila se queda sin datos personales)
    PSEUDONYMIZE = 'pseudonymize'    # se sustituye `columns` por su HMAC (queda un registro mínimo, sin el dato en claro)
    KEEP = 'keep'                    # se conserva (siempre con `reason`)
    NOT_APPLICABLE = 'not_applicable'  # esa tarea no toca esta tabla (siempre con `reason`)


@dataclass(frozen=True)
class Rule:
    action: Action
    columns: Tuple[str, ...] = ()
    reason: str = ''
    pending: bool = False  # decisión aún sin tomar: lo que se aplica hoy es un valor por defecto prudente (no borrar de más)


@dataclass(frozen=True)
class Locate:
    """Cómo se encuentran las filas de un cliente: `kind` dice por qué (self = la tabla de reservas, client, booking, phone, email)."""
    kind: str
    columns: Tuple[str, ...]
    scope: str = ''  # columna que acota al local (LOCAL_SCOPE) cuando la identidad es un teléfono o un correo


@dataclass(frozen=True)
class ClientDataEntry:
    table: str
    description: str
    locate: Locate
    columns: Tuple[str, ...]      # columnas que contienen datos personales
    links: Tuple[str, ...]        # columnas que solo enlazan con una persona (client_id, booking_id)
    export: Tuple[str, ...]       # columnas que se entregan al ejercer el derecho de acceso; () = no se exporta
    separation: Rule              # a los 18 meses de la cita (#220)
    erase: Rule                   # a petición del cliente (#224)
    inactivity: Rule              # tras 24 meses sin actividad (#226)
    not_personal: Tuple[Tuple[str, str], ...] = ()  # (columna, motivo): se parece a un dato personal pero no lo es
    notes: str = ''


CLIENT_DATA_MAP: Dict[str, ClientDataEntry] = {e.table: e for e in (
    ClientDataEntry(
        table='booking',
        description='La reserva: nombre, teléfono, correo y comentario del cliente junto con el hecho de negocio (fecha, servicios, estado).',
        locate=Locate('self', ('client_id', 'client_tlf', 'client_email')),
        columns=('client_name', 'client_tlf', 'client_email', 'comment'),
        links=('client_id',),
        export=('client_name', 'client_tlf', 'client_email', 'comment', 'datetime_init', 'datetime_end', 'datetime_created', 'status_id', 'worker_id'),
        separation=Rule(Action.DELETE, reason='Se borra la fila entera, no se vacía: los hechos (servicio, hora, duración, importe) ya están en el almacén, sin datos '
                        'personales. Solo si el ETL verificó la copia.'),
        erase=Rule(Action.DELETE, reason='Igual que a los 18 meses: los hechos ya están en el almacén sin datos personales. Si el ETL aún no copió la reserva, se copia antes (es idempotente).'),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Las reservas ya se borraron a los 18 meses; al borrar `client` la clave ajena pone `client_id` a NULL en las que queden.'),
        not_personal=(('email_confirm', 'indicador de envío del correo'), ('email_confirmed', 'indicador de envío del correo'),
                      ('email_cancelled', 'indicador de envío del correo'), ('email_updated', 'indicador de envío del correo')),
        notes='Las reservas futuras de un cliente suprimido se cancelan antes de borrarlas (decisión del titular, #224). '
              'Los clientes antiguos pueden tener `client_id` NULL: se localizan por teléfono o correo.'),
    ClientDataEntry(
        table='client',
        description='Identidad del cliente en un local: su teléfono normalizado.',
        locate=Locate('phone', ('phone_norm',), LOCAL_SCOPE),
        columns=('phone_norm',),
        links=(),
        export=('phone_norm', 'datetime_created'),
        separation=Rule(Action.KEEP, reason='Es la identidad del cliente activo y el vínculo de sus inscripciones; vive hasta la inactividad.'),
        erase=Rule(Action.DELETE, reason='Sus estadísticas ya están en el almacén; allí su referencia queda como un número sin nadie detrás (decisión 07/12).'),
        inactivity=Rule(Action.DELETE, reason='Igual que la supresión.'),
        notes='Borrarla arrastra por cascada `reminder_enrollment` y deja `booking.client_id` a NULL.'),
    ClientDataEntry(
        table='reminder_enrollment',
        description='Inscripción del cliente en el despliegue gradual de recordatorios de un canal.',
        locate=Locate('client', ('client_id',)),
        columns=(),
        links=('client_id',),
        export=('channel', 'source', 'datetime_created'),
        separation=Rule(Action.KEEP, reason='Cuelga del cliente, no de la reserva: vive mientras exista el cliente.'),
        erase=Rule(Action.DELETE),
        inactivity=Rule(Action.DELETE)),
    ClientDataEntry(
        table='reminder_consent',
        description='Decisión sobre los recordatorios de ESA reserva, con la copia del texto que vio el cliente. Sin fila = no acepta.',
        locate=Locate('booking', ('booking_id',)),
        columns=(),
        links=('booking_id',),
        export=('accepted', 'consent_text', 'datetime_created'),
        separation=Rule(Action.DELETE, reason='Cuelga de la reserva (borrado en cascada). Cada reserva futura lleva su propia casilla y su prueba; la decisión de una reserva de hace más de 18 meses no cambia ningún envío (#240 aplazada hasta que haya promociones, #238).'),
        erase=Rule(Action.DELETE),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Ya borrada con su reserva a los 18 meses.')),
    ClientDataEntry(
        table='reminder',
        description='Un recordatorio por reserva y hora de cita: estado, intentos y canal. No guarda datos personales.',
        locate=Locate('booking', ('booking_id',)),
        columns=(),
        links=('booking_id',),
        export=('appointment_start', 'channel', 'status', 'attempts', 'datetime_created', 'datetime_updated'),
        separation=Rule(Action.NOT_APPLICABLE, reason='Sin datos personales; lo purga el paso `reminders` de la purga a los 90 días (docs/purge.md).'),
        erase=Rule(Action.DELETE),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Sin datos personales; ya purgado a los 90 días.')),
    ClientDataEntry(
        table='service_booking',
        description='Servicios de una reserva (union). Enlaza la reserva con el servicio y guarda su precio al reservar.',
        locate=Locate('booking', ('booking_id',)),
        columns=(),
        links=('booking_id',),
        export=('service_id', 'price'),
        separation=Rule(Action.DELETE, reason='Se borra con su reserva. Se va por cascada (`ON DELETE CASCADE`, #220) y el borrado la elimina además a mano.'),
        erase=Rule(Action.DELETE, reason='Se borra con su reserva (mismo motivo que a los 18 meses).'),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Sin datos personales.')),
    ClientDataEntry(
        table='booking_staff_creation',
        description='Peluquero que creó la reserva desde el backoffice (#248). Solo enlaza la reserva con un peluquero: es dato del personal, no del cliente.',
        locate=Locate('booking', ('booking_id',)),
        columns=(),
        links=('booking_id',),
        export=(),
        separation=Rule(Action.DELETE, reason='Se borra con su reserva por `ON DELETE CASCADE`.'),
        erase=Rule(Action.DELETE, reason='Se borra con su reserva (mismo motivo que a los 18 meses).'),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Sin datos personales del cliente.')),
    ClientDataEntry(
        table='blocked_email',
        description='Correo que no quiere recibir recordatorios en un local (la baja del cliente).',
        locate=Locate('email', ('email_norm',), LOCAL_SCOPE),
        columns=('email_norm',),
        links=(),
        export=('email_norm', 'source', 'datetime_created'),
        separation=Rule(Action.KEEP, reason='Honra la baja del cliente: sin ella se le volvería a escribir.'),
        erase=Rule(Action.PSEUDONYMIZE, ('email_norm',),
                   reason='Se conserva solo un registro seudonimizado (HMAC, `hmac:<64 hex>`) para seguir respetando la baja; se declara en la política (decidido el 13/12, #224).'),
        inactivity=Rule(Action.KEEP, reason='La baja se respeta mientras exista el correo; no depende del identificador de cliente.')),
    ClientDataEntry(
        table='blocked_phone',
        description='Teléfono que no quiere recibir recordatorios por WhatsApp en un local (sin uso hasta que exista el canal).',
        locate=Locate('phone', ('phone_norm',), LOCAL_SCOPE),
        columns=('phone_norm',),
        links=(),
        export=('phone_norm', 'source', 'datetime_created'),
        separation=Rule(Action.KEEP, reason='Honra la baja del cliente: sin ella se le volvería a escribir.'),
        erase=Rule(Action.PSEUDONYMIZE, ('phone_norm',),
                   reason='Se conserva solo un registro seudonimizado (HMAC, `hmac:<64 hex>`) para seguir respetando la baja; se declara en la política (decidido el 13/12, #224).'),
        inactivity=Rule(Action.KEEP, reason='La baja se respeta mientras exista el teléfono; no depende del identificador de cliente.')),
    ClientDataEntry(
        table='local_reminder_excluded_phone',
        description='Teléfonos que no cuentan como cliente (de prueba, del propio salón o inventados), con un motivo libre.',
        locate=Locate('phone', ('phone_norm',), LOCAL_SCOPE),
        columns=('phone_norm',),
        links=(),
        export=('phone_norm', 'reason', 'datetime_created'),
        separation=Rule(Action.KEEP, reason='Configuración del local, no un dato de su clientela: no depende de las reservas.'),
        erase=Rule(Action.DELETE, reason='Solo si el número es el de quien pide la supresión, es decir, por el canal teléfono: por correo no se toca, es un ajuste del salón.'),
        inactivity=Rule(Action.NOT_APPLICABLE, reason='Configuración del local, no depende del identificador de cliente.')),
)}

# Tablas con teléfono, correo o columnas de cliente que NO son datos de un cliente que reserva: motivo obligatorio.
NOT_CLIENT_DATA: Dict[str, str] = {
    'local': 'Datos del negocio (nombre, teléfono y correo del local). El titular del negocio no es un cliente que reserva.',
    'local_settings': 'Contacto público del negocio (correos y teléfono de contacto y de soporte).',
    'smtp_settings': 'Credenciales y remitente del negocio para enviar correos.',
    'worker': 'Empleados del local: otro interesado, con su propia actividad en el registro de tratamientos (se suprimen al darlos de baja).',
    'privacy_request': 'Registro de solicitudes de acceso y supresión (#223, #224): solo un HMAC del identificador, nunca el correo ni el teléfono en claro (el identificador cifrado de un enlace vivo se borra al usarlo o caducar).',
    'session_token': 'Identificadores de sesión: no guardan datos del cliente (la reserva del token de usuario solo va dentro del JWT); `name` es el nombre de un token de administración.',
}

# Columnas que obligan a clasificar una tabla: teléfono, correo o nombre de cliente, `client_id`, y las claves ajenas a `client`/`booking`
_SENSITIVE_NAME = re.compile(r'(phone|tlf|e?mail|^client_)', re.IGNORECASE)
_LINK_TARGETS = ('client.id', 'booking.id')


def sensitive_columns(table) -> List[str]:
    """Columnas de una tabla (de SQLAlchemy) que la hacen candidata a contener datos de un cliente."""
    found = []
    for column in table.columns:
        points_to_person = any(fk.target_fullname in _LINK_TARGETS for fk in column.foreign_keys)
        if _SENSITIVE_NAME.search(column.name) or points_to_person:
            found.append(column.name)
    return found


def get(table: str) -> ClientDataEntry:
    return CLIENT_DATA_MAP[table]


def mapped_tables() -> List[str]:
    return list(CLIENT_DATA_MAP)


def entries_with_action(use: str, *actions: Action) -> List[ClientDataEntry]:
    """Entradas cuya regla de `use` (separation, erase, inactivity) es una de `actions`; lo que consume cada tarea."""
    return [e for e in CLIENT_DATA_MAP.values() if getattr(e, use).action in actions]


def exportable() -> List[ClientDataEntry]:
    return [e for e in CLIENT_DATA_MAP.values() if e.export]


def pending_decisions() -> List[Tuple[str, str]]:
    """(tabla, tarea) de las reglas con una decisión todavía sin tomar."""
    return [(e.table, use) for e in CLIENT_DATA_MAP.values() for use in ('separation', 'erase', 'inactivity') if getattr(e, use).pending]


def problems(metadata) -> List[str]:
    """Incoherencias entre el mapa y las tablas reales. Lista vacía = todo en orden."""
    out: List[str] = []
    tables = metadata.tables
    for name, table in sorted(tables.items()):
        if name in CLIENT_DATA_MAP or name in NOT_CLIENT_DATA:
            continue
        columns = sensitive_columns(table)
        if columns:
            out.append(f'La tabla `{name}` tiene columnas de cliente ({", ".join(columns)}) y no está en CLIENT_DATA_MAP ni en NOT_CLIENT_DATA.')
    for name in sorted(set(CLIENT_DATA_MAP) & set(NOT_CLIENT_DATA)):
        out.append(f'La tabla `{name}` está a la vez en CLIENT_DATA_MAP y en NOT_CLIENT_DATA.')
    for name, reason in NOT_CLIENT_DATA.items():
        if name not in tables:
            out.append(f'NOT_CLIENT_DATA menciona `{name}`, que ya no existe.')
        if not reason.strip():
            out.append(f'NOT_CLIENT_DATA[`{name}`] no explica por qué no es dato de cliente.')
    for entry in CLIENT_DATA_MAP.values():
        out += _entry_problems(entry, tables.get(entry.table))
    return out


def _entry_problems(entry: ClientDataEntry, table) -> List[str]:
    if table is None:
        return [f'CLIENT_DATA_MAP menciona `{entry.table}`, que ya no existe.']
    out: List[str] = []
    names = {c.name: c for c in table.columns}
    declared = set(entry.columns) | set(entry.links) | {c for c, _ in entry.not_personal}

    def need(columns: Iterable[str], what: str):
        for column in columns:
            if column not in names:
                out.append(f'`{entry.table}`: {what} menciona la columna `{column}`, que no existe.')

    need(entry.columns, 'columns')
    need(entry.links, 'links')
    need(entry.locate.columns, 'locate')
    need(entry.export, 'export')
    need([c for c, _ in entry.not_personal], 'not_personal')
    if entry.locate.scope:
        need([entry.locate.scope], 'locate.scope')
    for column in sensitive_columns(table):
        if column not in declared:
            out.append(f'`{entry.table}`: la columna `{column}` parece de cliente y no está en columns, links ni not_personal.')
    for column, reason in entry.not_personal:
        if not reason.strip():
            out.append(f'`{entry.table}`: not_personal `{column}` sin motivo.')
    if not entry.columns and not entry.links:
        out.append(f'`{entry.table}`: sin columns ni links no hay nada que mapear.')
    for use in ('separation', 'erase', 'inactivity'):
        out += _rule_problems(entry, use, getattr(entry, use), names)
    covered = entry.erase.columns if entry.erase.action in (Action.NULL_COLUMNS, Action.PSEUDONYMIZE) else ()
    if entry.columns and entry.erase.action != Action.DELETE and not set(entry.columns) <= set(covered):
        out.append(f'`{entry.table}`: la supresión no cubre todas sus columnas personales ({", ".join(entry.columns)}).')
    return out


def _rule_problems(entry: ClientDataEntry, use: str, rule: Rule, names: Dict[str, object]) -> List[str]:
    out: List[str] = []
    where = f'`{entry.table}`.{use}'
    if rule.action in (Action.KEEP, Action.NOT_APPLICABLE) and not rule.reason.strip():
        out.append(f'{where}: {rule.action.value} sin motivo.')
    if rule.action in (Action.NULL_COLUMNS, Action.PSEUDONYMIZE):
        if not rule.columns:
            out.append(f'{where}: {rule.action.value} sin columnas.')
        for column in rule.columns:
            if column not in names:
                out.append(f'{where}: la columna `{column}` no existe.')
            elif rule.action == Action.NULL_COLUMNS and not names[column].nullable:
                out.append(f'{where}: la columna `{column}` no admite NULL y no se puede vaciar.')
    if rule.action == Action.DELETE and rule.columns:
        out.append(f'{where}: delete no lleva columnas.')
    if rule.pending and not rule.reason.strip():
        out.append(f'{where}: decisión pendiente sin explicar.')
    return out
