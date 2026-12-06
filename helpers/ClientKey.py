"""`client_key` (#219): identificador seudónimo de un cliente, calculado y nunca guardado en la BD operativa.

`client_key = HMAC-SHA256(clave_del_local, teléfono_normalizado)` en hexadecimal (64 caracteres). La clave de cada local se deriva
con HKDF-SHA256 de una **clave maestra**, así dos locales nunca producen la misma clave para el mismo teléfono y no se pueden
cruzar. Mientras un cliente existe su teléfono sigue en `client.phone_norm`: la clave se calcula al vuelo cuando hace falta fuera de
la BD operativa (el almacén, #221/#222) o al dar de baja la clave (#226). Por eso rotar es recalcular desde `client.phone_norm`.

**Clave maestra.** Vive en la BD (`client_key_secret`, compartida por los dos servidores, así no puede haber dos claves distintas)
cifrada con AES-256-GCM, y se abre con `CLIENT_KEY_KEK`, el único secreto de entorno (en el servidor que calcula claves). La clave en
claro solo existe en memoria del proceso que la carga.

**Qué protege y qué no.** Protege el almacén (#222) y lo que salga de él: sus `client_key` no se pueden vincular a teléfonos sin la clave
maestra. **No protege la BD operativa**: `client.phone_norm` está en claro en esa misma BD y en sus backups. Y la KEK está en el servidor
primario, que también tiene la BD: quien comprometa ese servidor lo tiene todo. Es una barrera para el almacén y los exports, no para el
primario.

**Un seudónimo no es anónimo.** Un teléfono tiene pocas combinaciones posibles: quien tenga la clave maestra y las claves del almacén
puede recuperar los teléfonos por fuerza bruta. La protección es no tener ambas cosas juntas. Ver `docs/client-key.md`.

Este módulo no registra nunca claves ni teléfonos; los eventos `client_key.*` solo llevan versiones y recuentos.
"""
import base64
import binascii
import hashlib
import hmac
import os
import threading
from typing import List, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.exc import IntegrityError

import globals as app_globals
from db import addAndCommit, db, deleteAndCommit
from globals import log
from helpers.error.ClientKeyError.KekMissingException import KekMissingException
from helpers.error.ClientKeyError.KeyDecryptionException import KeyDecryptionException
from helpers.error.ClientKeyError.KeyNotInitializedException import KeyNotInitializedException
from helpers.error.ClientKeyError.KeyVersionExistsException import KeyVersionExistsException
from models.client_key_secret import ClientKeySecretModel

KEY_BYTES = 32
NONCE_BYTES = 12
WRAPPED_BYTES = NONCE_BYTES + KEY_BYTES + 16  # nonce + clave + etiqueta GCM
HKDF_SALT = b'booking-api/client-key/v1'
MIN_PHONE_DIGITS, MAX_PHONE_DIGITS = 8, 15  # E.164 sin '+'
CREATE_RETRIES = 3


# --------------------------------------------------------------------------------------------------------------------
# Clave de cifrado (KEK) y cifrado de la clave maestra
# --------------------------------------------------------------------------------------------------------------------

def generate_kek() -> str:
    """Una clave de cifrado nueva (32 bytes aleatorios en base64) para ponerla en `CLIENT_KEY_KEK`."""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode('ascii')


def _decode_kek(raw) -> bytes:
    raw = (raw or '').strip()
    if not raw:
        raise KekMissingException()
    try:
        kek = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise KekMissingException() from None
    if len(kek) != KEY_BYTES:
        raise KekMissingException()
    return kek


def _kek() -> bytes:
    return _decode_kek(app_globals.CLIENT_KEY_KEK)


def _associated_data(version: int) -> bytes:
    return b'client-key-master:v%d' % version  # liga el cifrado a su versión


def wrap_master_key(master: bytes, version: int, kek: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(kek).encrypt(nonce, master, _associated_data(version))


def unwrap_master_key(blob: bytes, version: int, kek: bytes) -> bytes:
    blob = bytes(blob)
    if len(blob) != WRAPPED_BYTES:
        raise KeyDecryptionException()
    try:
        return AESGCM(kek).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], _associated_data(version))
    except InvalidTag:
        raise KeyDecryptionException() from None  # sin encadenar: el motivo interno no aporta nada y no debe filtrar nada


# --------------------------------------------------------------------------------------------------------------------
# Versiones de la clave maestra (BD)
# --------------------------------------------------------------------------------------------------------------------

def versions() -> List[ClientKeySecretModel]:
    return ClientKeySecretModel.query.order_by(ClientKeySecretModel.version).all()


def active_version() -> Optional[int]:
    """Número de la versión vigente (la mayor) o `None` si aún no hay ninguna."""
    row = ClientKeySecretModel.query.order_by(ClientKeySecretModel.version.desc()).first()
    return row.version if row else None


def create_master_key(version: Optional[int] = None) -> int:
    """Genera una clave maestra nueva, la cifra y la guarda. Devuelve el número de versión. Exige `CLIENT_KEY_KEK` (falla antes de escribir).

    - Con `version` (lo que usa el script de administración: `init` pide la 1, `rotate` la siguiente a la que vio) crea **exactamente esa**
      versión: si otro proceso se adelantó, lanza `KeyVersionExistsException` y no crea ninguna otra, así una orden repetida o lanzada a la vez
      no produce una rotación que nadie pidió.
    - Sin `version`, crea la siguiente; si dos procesos chocan, la restricción UNIQUE deja pasar a uno y el otro reintenta con la siguiente.
    """
    kek = _kek()
    for _ in range(1 if version is not None else CREATE_RETRIES):
        number = version if version is not None else (active_version() or 0) + 1
        row = ClientKeySecretModel(version=number, wrapped_key=wrap_master_key(os.urandom(KEY_BYTES), number, kek))
        try:
            addAndCommit(row)
        except IntegrityError:
            if version is not None:
                raise KeyVersionExistsException() from None
            continue
        log(f'Client key version {number} created.', event='client_key.created', version=number)
        return number
    raise RuntimeError('no se pudo crear la versión de la clave del cliente')


def retire_versions_below(version: int) -> List[int]:
    """Borra las versiones anteriores a `version` (que debe existir) cuando todo lo que dependía de ellas ya se recalculó."""
    keep = ClientKeySecretModel.query.filter_by(version=version).first()
    if keep is None:
        raise KeyNotInitializedException(f'La versión {version} no existe: no se retira nada.')
    unwrap_master_key(keep.wrapped_key, keep.version, _kek())  # no se borra lo antiguo si la que se queda no se abre con la KEK actual
    old = ClientKeySecretModel.query.filter(ClientKeySecretModel.version < version).all()
    removed = sorted(row.version for row in old)
    if old:
        deleteAndCommit(*old)
        log(f'Client key versions retired: {len(removed)}.', event='client_key.retired', versions=removed, kept_from=version)
    return removed


def rewrap_all(old_kek: str) -> List[int]:
    """Cambio de `CLIENT_KEY_KEK` sin perder la clave maestra: abre todas las versiones con `old_kek` y las vuelve a cifrar con la KEK actual.

    Todo o nada: primero se abren todas (si una no se abre con `old_kek`, falla sin tocar nada) y después se guardan en una sola transacción.
    Las claves maestras no cambian, así que todos los `client_key` siguen valiendo. Devuelve las versiones re-cifradas.

    **No cierra una filtración de la KEK:** quien tenga una copia antigua de la BD (los backups duran 35 días) la sigue abriendo con la KEK
    antigua. Ante una filtración hay que rotar también la clave maestra y recalcular (`docs/client-key.md`).
    """
    new = _kek()
    old = _decode_kek(old_kek)
    rows = ClientKeySecretModel.query.order_by(ClientKeySecretModel.version).with_for_update().all()  # bloquea las filas: nadie rota a mitad
    plain = {row.version: unwrap_master_key(row.wrapped_key, row.version, old) for row in rows}
    for row in rows:
        row.wrapped_key = wrap_master_key(plain[row.version], row.version, new)
    if rows:
        addAndCommit(*rows)
        log(f'Client key versions re-encrypted: {len(rows)}.', event='client_key.rewrapped', versions=[r.version for r in rows])
    return [r.version for r in rows]


def check_versions() -> dict:
    """`{version: True/False}`: si cada versión guardada se abre con la `CLIENT_KEY_KEK` actual. No devuelve ninguna clave."""
    kek = _kek()
    result = {}
    for row in versions():
        try:
            unwrap_master_key(row.wrapped_key, row.version, kek)
            result[row.version] = True
        except KeyDecryptionException:
            result[row.version] = False
    return result


# --------------------------------------------------------------------------------------------------------------------
# Cálculo del client_key
# --------------------------------------------------------------------------------------------------------------------

class ClientKeyring:
    """Una versión de la clave maestra cargada en memoria, para calcular `client_key`. Úsalo por lote, no por cliente.

    Guarda la clave maestra solo en memoria y no se puede imprimir ni registrar por error (`repr` no la lleva).
    """
    __slots__ = ('version', '_master', '_local_keys', '_lock')

    def __init__(self, version: int, master: bytes):
        self.version = version
        self._master = master
        self._local_keys = {}
        self._lock = threading.Lock()

    def __repr__(self):
        return f'<ClientKeyring v{self.version}>'

    def _local_key(self, local_id: str) -> bytes:
        with self._lock:
            key = self._local_keys.get(local_id)
            if key is None:
                key = HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=HKDF_SALT,
                           info=b'client-key|local|' + local_id.encode('utf-8')).derive(self._master)
                self._local_keys[local_id] = key
            return key

    def client_key(self, local_id: str, phone_norm: str) -> str:
        """Identificador seudónimo del cliente de `local_id` con ese teléfono normalizado (E.164 sin '+'). Determinista."""
        if not local_id or not isinstance(local_id, str):
            raise ValueError('local_id obligatorio')
        phone = phone_norm if isinstance(phone_norm, str) else ''
        if not phone.isascii() or not phone.isdigit() or not MIN_PHONE_DIGITS <= len(phone) <= MAX_PHONE_DIGITS:
            raise ValueError('teléfono no normalizado')  # nunca se calcula una clave de un dato que no es un teléfono
        return hmac.new(self._local_key(local_id), phone.encode('ascii'), hashlib.sha256).hexdigest()


def load_keyring(version: Optional[int] = None) -> ClientKeyring:
    """Carga la versión indicada (por defecto la vigente) y la abre con `CLIENT_KEY_KEK`."""
    kek = _kek()
    query = ClientKeySecretModel.query
    row = query.filter_by(version=version).first() if version is not None else query.order_by(ClientKeySecretModel.version.desc()).first()
    if row is None:
        raise KeyNotInitializedException()
    return ClientKeyring(row.version, unwrap_master_key(row.wrapped_key, row.version, kek))
