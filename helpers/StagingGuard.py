"""Modo de pruebas (#252, docs/staging.md): la protección que hace imposible que un despliegue de ensayo toque producción.

Con `STAGING_MODE` encendido (solo lo enciende `docker/docker-compose.staging.yml`, en el secundario):

1. `enforce()` se llama al importar `globals.py`: si la BD, Redis, el broker de Celery o el almacén de datos apuntan a algo que no sea un
   servidor local de pruebas, el proceso **no arranca** (ni la API ni ningún worker o beat). Es la red de seguridad de la configuración: el
   `.env` del secundario apunta a la BD del primario y `globals.py` carga el `.env` con `override=True`, así que un solape mal montado
   haría que el entorno de pruebas escribiera en producción. Con esta comprobación, ese error acaba en un arranque fallido, no en datos.
2. `email_allowed()` filtra el envío de emails: los datos y los ajustes SMTP son los reales, así que sin filtro un ensayo escribiría a clientes
   reales. Solo se entrega a los destinatarios de `STAGING_EMAIL_ALLOWLIST` (direcciones o `@dominio`); el resto se registra y se descarta.

Sin dependencias del proyecto (no importa `globals`), para poder usarlo desde `globals.py` y en los tests sin efectos secundarios.
"""
import os
from email.utils import getaddresses
from urllib.parse import urlparse

# Nombres con los que el compose de pruebas llama a su propia BD y su propio Redis (más el propio contenedor).
DEFAULT_LOCAL_HOSTS = ('database', 'redis', 'localhost', '127.0.0.1')

_TRUE = ('1', 'true', 'yes')


class StagingIsolationError(RuntimeError):
    """El modo de pruebas está activo y la configuración podría tocar algo real."""


def _truthy(value):
    return str(value or '').strip().lower() in _TRUE


def is_staging(env=None):
    """`STAGING_MODE` encendido. Se lee del entorno en cada llamada (el valor lo fija el compose y no cambia en ejecución)."""
    return _truthy((os.environ if env is None else env).get('STAGING_MODE'))


def _csv(value):
    return [item.strip().lower() for item in str(value or '').split(',') if item.strip()]


def local_hosts(env=None):
    env = os.environ if env is None else env
    return set(_csv(env.get('STAGING_LOCAL_HOSTS'))) or set(DEFAULT_LOCAL_HOSTS)


def _host_of_url(url):
    """Host de una URL de conexión (`mysql+pymysql://u:p@host:3306/db`, `redis://:p@host:6379/0`). `sqlite:` no tiene host y es local."""
    url = str(url or '').strip()
    if not url or url.startswith('sqlite'):
        return None
    try:
        return (urlparse(url).hostname or '').lower() or None
    except ValueError:
        return '<url no válida>'


def isolation_problems(values, env=None):
    """Lista de problemas (vacía = aislado). `values` son los valores efectivos ya calculados por `globals.py`.

    Nunca incluye contraseñas ni URL completas: solo el nombre de la variable y el host, porque el mensaje acaba en los logs.
    """
    allowed = local_hosts(env)
    problems = []

    def check_host(name, host):
        if host and host.lower() not in allowed:
            problems.append(f"{name} apunta a '{host}', que no es un servidor local de pruebas ({', '.join(sorted(allowed))})")

    check_host('DATABASE_HOST', values.get('DATABASE_HOST'))
    check_host('REDIS_HOST', values.get('REDIS_HOST'))
    for name in ('DATABASE_URI', 'CELERY_BROKER_URL', 'CELERY_RESULT_BACKEND', 'WAREHOUSE_DATABASE_URI'):
        check_host(name, _host_of_url(values.get(name)))

    # La subida de logs a la API de backup es otro destino externo con credenciales reales.
    if str(values.get('HOST_BACKUP_API') or '').strip():
        problems.append('HOST_BACKUP_API está definido: el modo de pruebas no sube nada a servicios externos')
    return problems


def enforce(values, env=None):
    """No hace nada si `STAGING_MODE` está apagado (producción y desarrollo). Si está encendido y algo no es local, lanza el error."""
    if not is_staging(env):
        return
    problems = isolation_problems(values, env)
    if problems:
        raise StagingIsolationError('STAGING_MODE: configuración no aislada, el proceso no arranca. ' + '; '.join(problems))


def email_allowed(recipient, env=None):
    """True si en el modo de pruebas se puede entregar a `recipient`. Fuera del modo de pruebas siempre es True.

    `STAGING_EMAIL_ALLOWLIST`: direcciones (`yo@dominio.es`) o dominios (`@dominio.es`), separados por comas. Vacía = no se entrega a nadie.
    """
    env = os.environ if env is None else env
    if not is_staging(env):
        return True
    addresses = [address.strip().lower() for _, address in getaddresses([str(recipient or '')])]
    allowlist = _csv(env.get('STAGING_EMAIL_ALLOWLIST'))
    if not addresses or not all('@' in address for address in addresses):
        return False
    # Con varios destinatarios hace falta que lo sean todos: uno real basta para que el mensaje no salga.
    return all(address in allowlist or '@' + address.rsplit('@', 1)[1] in allowlist for address in addresses)
