"""Sincronización de los ficheros públicos (logos, galería y páginas) entre servidores (#319, docs/file-sync.md).

Cada servidor tiene su propio disco, pero comparten la base de datos. La tabla `file` guarda la huella del contenido vigente (`sha256`) y la
URL del servidor que lo subió (`source_url`). Con eso cada servidor:

- descarga al vuelo un fichero registrado que le falta (`read_public_file`);
- con `run_sync` (diario o a mano) descarga los que faltan o han cambiado y retira a una papelera los que ya no están en la base de datos.

Protecciones: no se retira nada si la consulta falla o la tabla llega vacía; solo se toca `public/<local>/images/{logos,gallery}` y
`public/<local>/pages`; no se toca lo modificado hace menos de 10 minutos; un fichero sin huella no se descarga ni se retira; si el origen
está caído o la huella no coincide se conserva la copia local. El manifiesto (huella, tamaño y fecha) solo evita recalcular huellas.
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import time
import uuid as uuid_lib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Optional
from urllib.parse import quote, urlsplit

import requests
from flask import has_request_context, request
from sqlalchemy.exc import SQLAlchemyError

import globals as g
from db import addAndCommit, rollback
from helpers.error.FileSyncError.FileDownloadException import FileDownloadException
from helpers.path import getFile
from models.file import FileModel

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

SYNC_HEADER = 'X-File-Sync'  # quien recibe una petición con esta cabecera nunca descarga a su vez (evita bucles)

CONNECT_TIMEOUT_S = 3
READ_TIMEOUT_S = 10
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
FAILURE_CACHE_S = 60
RECENT_FILE_S = 600
TRASH_RETENTION_S = 30 * 24 * 3600

TMP_PREFIX = '.sync-'
TMP_SUFFIX = '.tmp'
TRASH_FORMAT = '%Y%m%d-%H%M%S'

_LOCAL_ID = re.compile(r'^[A-Za-z0-9_-]+$')

# Fallos recientes de la descarga al vuelo, por proceso: {(local_id, path, sha256): instante hasta el que no se reintenta}.
_recent_failures = {}


@dataclass(frozen=True)
class FileRecord:
    local_id: str
    path: str
    sha256: Optional[str]
    source_url: Optional[str]

    @property
    def key(self):
        return f'{self.local_id}/{self.path}'

    @classmethod
    def from_model(cls, model):
        return cls(str(model.local_id), model.path, model.sha256, model.source_url)


@dataclass
class SyncReport:
    dry_run: bool
    status: str = 'done'  # done | skipped | failed
    note: Optional[str] = None
    checked: int = 0
    unchanged: int = 0
    downloaded: list = field(default_factory=list)  # faltaban
    updated: list = field(default_factory=list)  # habían cambiado
    removed: list = field(default_factory=list)  # ya no están en la base de datos (van a la papelera)
    registered: list = field(default_factory=list)  # solo en la carga inicial
    skipped: list = field(default_factory=list)  # [{file, reason}]
    failed: list = field(default_factory=list)  # [{file, reason}]

    def skip(self, key, reason):
        self.skipped.append({'file': key, 'reason': reason})

    def fail(self, key, reason):
        self.failed.append({'file': key, 'reason': reason})

    def as_dict(self):
        return asdict(self)


# ---- Rutas y utilidades ------------------------------------------------------------------------------------------------------------------

def self_url():
    """URL pública de este servidor (`FILE_SYNC_SELF_URL`), sin barra final; None si no está configurada o no es válida."""
    url = (g.FILE_SYNC_SELF_URL or '').strip().rstrip('/')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.netloc or len(url) > 200:
        return None
    return url


def public_root():
    return os.path.join(os.getcwd(), os.getenv('PUBLIC_FOLDER'))


def local_path(local_id, path):
    return os.path.join(public_root(), str(local_id), *path.split('/'))


def work_folder():
    return os.path.join(os.getcwd(), os.getenv('FILE_SYNC_FOLDER') or g.FILE_SYNC_FOLDER)


def managed_folders():
    return [f'{g.IMAGES_FOLDER}/{g.IMAGE_TYPE_LOGOS}', f'{g.IMAGES_FOLDER}/{g.IMAGE_TYPE_GALLERY}', g.PAGES_FOLDER]


def is_managed_path(local_id, path):
    folder, _, name = path.rpartition('/')
    return bool(_LOCAL_ID.match(str(local_id))) and folder in managed_folders() and bool(name) and not name.startswith('.') and '\\' not in name


def sha256_of_file(file_path):
    digest = hashlib.sha256()
    with open(file_path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _give_to_folder_owner(file_path, folder):
    """Un proceso root (worker o script en el contenedor) deja el fichero al dueño de la carpeta, para que la web pueda volver a escribirlo."""
    if getattr(os, 'geteuid', None) and os.geteuid() == 0:
        owner = os.stat(folder)
        os.chown(file_path, owner.st_uid, owner.st_gid)


def write_atomic(target, content):
    """Escribe en un temporal de la misma carpeta y lo renombra: nunca se sirve un fichero a medias."""
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    temporary = os.path.join(folder, f'{TMP_PREFIX}{uuid_lib.uuid4().hex}{TMP_SUFFIX}')
    try:
        with open(temporary, 'wb') as handle:
            handle.write(content)
        os.chmod(temporary, 0o664)  # lo leen la web y los workers, que pueden ser usuarios distintos
        _give_to_folder_owner(temporary, folder)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


# ---- Descarga ----------------------------------------------------------------------------------------------------------------------------

def can_download(record):
    """Hay huella, el origen es otro servidor y la ruta es de las que se sincronizan."""
    if not record.sha256 or not record.source_url or not is_managed_path(record.local_id, record.path):
        return False
    return record.source_url.rstrip('/') != self_url()


def download_url(record):
    folder, _, name = record.path.rpartition('/')
    public = os.getenv('PUBLIC_FOLDER_URL')
    if folder == g.PAGES_FOLDER:
        route = f'pages/local/{record.local_id}/{quote(name)}'
    else:
        route = f'images/local/{record.local_id}/{folder.rpartition("/")[2]}/{quote(name)}'
    return f'{record.source_url.rstrip("/")}/{public}/{route}'


def download(record):
    """Contenido del fichero en el servidor de origen, comprobado contra la huella. Lanza `FileDownloadException`."""
    try:
        with requests.get(download_url(record), headers={SYNC_HEADER: '1'}, timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
                          allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise FileDownloadException(f'http_{response.status_code}')
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > MAX_DOWNLOAD_BYTES:
                    raise FileDownloadException('too_large')
    except requests.RequestException as e:
        raise FileDownloadException('unreachable') from e

    content = bytes(content)
    if hashlib.sha256(content).hexdigest() != record.sha256:
        raise FileDownloadException('hash_mismatch')
    return content


def read_public_file(local_id, path):
    """Contenido de un fichero público. Si falta en este servidor y está registrado, lo descarga de su origen y lo guarda.

    Lanza `FileNotFoundError` si no hay de dónde sacarlo y `FileDownloadException` si hay origen pero la descarga falla.
    """
    try:
        return getFile(local_id, path)
    except FileNotFoundError:
        content = _fetch_missing(local_id, path)
        if content is None:
            raise
        return content


def _fetch_missing(local_id, path):
    if not g.FILE_SYNC_ENABLED:
        return None
    if has_request_context() and request.headers.get(SYNC_HEADER):
        return None

    model = FileModel.query.filter_by(local_id=local_id, path=path).first()
    if model is None:
        return None
    record = FileRecord.from_model(model)
    if not can_download(record):
        return None

    failure_key = (record.local_id, record.path, record.sha256)
    if _recent_failures.get(failure_key, 0) > time.monotonic():
        raise FileDownloadException('recent_failure')

    try:
        content = download(record)
    except FileDownloadException as e:
        _recent_failures[failure_key] = time.monotonic() + FAILURE_CACHE_S
        g.log('A missing public file could not be downloaded.', level='WARNING', event='file_sync.download_failed',
              local_id=record.local_id, file=record.path, reason=e.reason)
        raise

    _recent_failures.pop(failure_key, None)
    try:
        write_atomic(local_path(record.local_id, record.path), content)
    except OSError:
        # Se sirve igualmente desde memoria; la siguiente petición volverá a intentar guardarlo.
        g.log_exception('A downloaded public file could not be saved.', event='file_sync.write_failed', local_id=record.local_id, file=record.path)
    else:
        g.log('A missing public file was downloaded.', event='file_sync.downloaded', local_id=record.local_id, file=record.path)
    return content


# ---- Manifiesto, bloqueo y papelera ------------------------------------------------------------------------------------------------------

def _manifest_file():
    return os.path.join(work_folder(), 'manifest.json')


def _load_manifest():
    try:
        with open(_manifest_file(), 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}  # solo es una caché: se reconstruye calculando las huellas


def _save_manifest(manifest):
    write_atomic(_manifest_file(), json.dumps(manifest, indent=1, sort_keys=True).encode('utf-8'))


def _cached_digest(manifest, key, file_path, stat):
    """Huella del fichero local; solo se recalcula si han cambiado el tamaño o la fecha (así se detectan las ediciones a mano)."""
    entry = manifest.get(key)
    if isinstance(entry, dict) and entry.get('size') == stat.st_size and entry.get('mtime_ns') == stat.st_mtime_ns and entry.get('sha256'):
        return entry['sha256']
    digest = sha256_of_file(file_path)
    manifest[key] = {'sha256': digest, 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
    return digest


@contextlib.contextmanager
def _exclusive_lock():
    """Bloqueo del sistema sin espera: entrega False si ya hay otra sincronización en marcha en este servidor."""
    os.makedirs(work_folder(), exist_ok=True)
    handle = open(os.path.join(work_folder(), '.lock'), 'a+')
    acquired = False
    try:
        try:
            if fcntl:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        try:
            if acquired and fcntl:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif acquired and msvcrt:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()


def _trash_target(stamp, key):
    target = os.path.join(work_folder(), 'trash', stamp, *key.split('/'))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    return target


def _purge_trash(now):
    trash = os.path.join(work_folder(), 'trash')
    if not os.path.isdir(trash):
        return
    for name in os.listdir(trash):
        try:
            created = datetime.strptime(name, TRASH_FORMAT).timestamp()
        except ValueError:
            continue
        if now - created > TRASH_RETENTION_S:
            shutil.rmtree(os.path.join(trash, name), ignore_errors=True)


# ---- Sincronización ----------------------------------------------------------------------------------------------------------------------

def _read_records():
    records = [FileRecord.from_model(model) for model in FileModel.query.all()]
    rollback()  # no mantener la transacción abierta mientras se descarga
    return records


def run_sync(dry_run=False, uuid=None):
    """Pone este servidor al día con la base de datos. Con `dry_run` solo informa de lo que haría. Necesita contexto de aplicación."""
    report = SyncReport(dry_run=dry_run)

    if g.STAGING_MODE and not dry_run:
        report.status, report.note = 'skipped', 'staging'
        return _finish(report, uuid)

    try:
        records = _read_records()
    except SQLAlchemyError:
        g.log_exception('The file list could not be read; nothing was touched.', event='file_sync.query_failed', uuid=uuid)
        rollback()
        report.status, report.note = 'failed', 'query_failed'
        return _finish(report, uuid)

    if not records:
        report.note = 'empty_table'  # ante la duda no se retira nada
        return _finish(report, uuid)

    with (contextlib.nullcontext(True) if dry_run else _exclusive_lock()) as acquired:
        if not acquired:
            report.status, report.note = 'skipped', 'already_running'
            return _finish(report, uuid)

        now = time.time()
        stamp = datetime.fromtimestamp(now).strftime(TRASH_FORMAT)
        manifest = _load_manifest()

        for record in records:
            report.checked += 1
            try:
                _sync_record(record, manifest, report, now, stamp, uuid)
            except OSError:
                g.log_exception('A public file could not be synchronised.', event='file_sync.write_failed', uuid=uuid,
                                local_id=record.local_id, file=record.path)
                report.fail(record.key, 'write_error')

        _remove_unregistered(records, manifest, report, now, stamp, uuid)

        if not dry_run:
            _purge_trash(now)
            _save_manifest(manifest)

    return _finish(report, uuid)


def _sync_record(record, manifest, report, now, stamp, uuid):
    if not record.sha256:
        report.skip(record.key, 'no_hash')
        return
    if not is_managed_path(record.local_id, record.path):
        report.skip(record.key, 'unmanaged_path')
        return

    target = local_path(record.local_id, record.path)
    try:
        stat = os.stat(target)
    except FileNotFoundError:
        stat = None

    if stat is not None:
        if _cached_digest(manifest, record.key, target, stat) == record.sha256:
            report.unchanged += 1
            return
        if now - stat.st_mtime < RECENT_FILE_S:
            report.skip(record.key, 'recently_modified')
            return

    if not can_download(record):
        report.fail(record.key, 'missing_at_origin' if stat is None else 'differs_from_database')
        return

    done = report.downloaded if stat is None else report.updated
    if report.dry_run:
        done.append(record.key)
        return

    try:
        content = download(record)
    except FileDownloadException as e:
        g.log('A public file could not be downloaded.', level='WARNING', event='file_sync.download_failed', uuid=uuid,
              local_id=record.local_id, file=record.path, reason=e.reason)
        report.fail(record.key, e.reason)
        return

    if stat is not None:
        shutil.copy2(target, _trash_target(stamp, record.key))  # copia de lo que se va a sustituir (p. ej. una edición a mano)
    write_atomic(target, content)
    new_stat = os.stat(target)
    manifest[record.key] = {'sha256': record.sha256, 'size': new_stat.st_size, 'mtime_ns': new_stat.st_mtime_ns}
    done.append(record.key)


def _remove_unregistered(records, manifest, report, now, stamp, uuid):
    registered = {record.key for record in records}
    root = public_root()
    if not os.path.isdir(root):
        return

    for local_id in sorted(os.listdir(root)):
        if not _LOCAL_ID.match(local_id):
            continue
        for folder in managed_folders():
            directory = os.path.join(root, local_id, *folder.split('/'))
            if not os.path.isdir(directory):
                continue
            for name in sorted(os.listdir(directory)):
                _remove_if_unregistered(os.path.join(directory, name), f'{local_id}/{folder}/{name}', registered, manifest, report, now, stamp, uuid)


def _remove_if_unregistered(file_path, key, registered, manifest, report, now, stamp, uuid):
    name = os.path.basename(file_path)
    try:
        if os.path.islink(file_path) or not os.path.isfile(file_path):
            return
        recent = now - os.stat(file_path).st_mtime < RECENT_FILE_S

        if name.startswith('.'):
            # Temporales propios que quedaron de una descarga interrumpida; el resto de ocultos no se toca.
            if name.startswith(TMP_PREFIX) and name.endswith(TMP_SUFFIX) and not recent and not report.dry_run:
                os.remove(file_path)
            return

        if key in registered:
            return
        if recent:  # una subida escribe el fichero antes de confirmar la fila
            report.skip(key, 'recently_modified')
            return
        if not report.dry_run:
            shutil.move(file_path, _trash_target(stamp, key))
            manifest.pop(key, None)
            g.log('A file no longer registered was moved to the trash.', event='file_sync.removed', uuid=uuid, local_id=key.split('/')[0], file=key)
        report.removed.append(key)
    except OSError:
        g.log_exception('An unregistered file could not be removed.', event='file_sync.write_failed', uuid=uuid, file=key)
        report.fail(key, 'write_error')


def _finish(report, uuid):
    g.log('Public files synchronisation finished.', level='WARNING' if report.failed or report.status == 'failed' else 'INFO',
          event='file_sync.run', uuid=uuid, outcome=report.status, note=report.note, dry_run=report.dry_run, checked=report.checked,
          unchanged=report.unchanged, downloaded=len(report.downloaded), updated=len(report.updated), removed=len(report.removed),
          skipped=len(report.skipped), failed=len(report.failed))
    return report


# ---- Carga inicial -----------------------------------------------------------------------------------------------------------------------

def register_existing(dry_run=False, uuid=None):
    """Anota huella y origen de los ficheros que ya están en este servidor. Ejecutar en el que tiene los originales."""
    report = SyncReport(dry_run=dry_run)
    origin = self_url()
    if origin is None:
        report.status, report.note = 'failed', 'self_url_not_configured'
        return report
    if g.STAGING_MODE and not dry_run:
        report.status, report.note = 'skipped', 'staging'
        return report

    changed = []
    for model in FileModel.query.all():
        record = FileRecord.from_model(model)
        report.checked += 1
        if record.sha256 and record.source_url:
            report.unchanged += 1
            continue
        if not is_managed_path(record.local_id, record.path):
            report.skip(record.key, 'unmanaged_path')
            continue
        try:
            digest = sha256_of_file(local_path(record.local_id, record.path))
        except FileNotFoundError:
            report.fail(record.key, 'missing_locally')
            continue
        if record.sha256 and record.sha256 != digest:
            report.fail(record.key, 'differs_from_database')
            continue
        report.registered.append(record.key)
        if not dry_run:
            model.sha256 = digest
            model.source_url = origin
            changed.append(model)

    if changed:
        addAndCommit(*changed)
    g.log('Existing public files were registered.', event='file_sync.registered', uuid=uuid, dry_run=dry_run, checked=report.checked,
          registered=len(report.registered), failed=len(report.failed))
    return report
