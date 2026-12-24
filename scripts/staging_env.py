"""Genera los ficheros de entorno del modo de pruebas (#252, docs/staging.md). Solo biblioteca estándar; lo ejecuta `scripts/staging.sh`.

    python scripts/staging_env.py --source .env --out docker/.env.staging --db-out docker/.env.staging.db --allow-email yo@dominio.es

Parte del `.env` real del servidor (para que el entorno de pruebas tenga la misma configuración: claves, plantillas, tiempos...) pero **quita todo
lo que apunta fuera** (BD, Redis, Celery, almacén, subida de backups, SSL, recordatorios, purga, sincronización de ficheros) y lo sustituye por servicios propios con
contraseñas nuevas al azar. `docker/.env.staging` se monta sobre `/app/.env` de los contenedores (si no, `globals.py` cargaría con
`override=True` el `.env` del servidor, que apunta a la BD del primario); `docker/.env.staging.db` solo lo ve el contenedor de la BD.
"""
import argparse
import os
import re
import secrets
import sys

# Claves que NUNCA se heredan del `.env` del servidor: o apuntan fuera, o las fija el entorno de pruebas.
DROP_EXACT = {
    'DATABASE_NAME', 'DATABASE_USER', 'DATABASE_PASS', 'DATABASE_HOST', 'DATABASE_PORT', 'DATABASE_URI', 'DATABASE_USER_ROOT', 'DATABASE_PASS_ROOT',
    'CELERY_BROKER_URL', 'CELERY_RESULT_BACKEND', 'REDIS_HOST', 'REDIS_PORT', 'REDIS_PASSWORD', 'REDIS_TEST_MODE',
    'HOST_BACKUP_API', 'USERNAME_BACKUP_API', 'PASSWORD_BACKUP_API', 'DB_BACKUP_ENDPOINT', 'LOG_BACKUP_ENDPOINT',
    'REMINDER_ENABLED', 'PURGE_ENABLED', 'EMAIL_TEST_MODE', 'TRUSTED_PROXIES',
    'FLASK_ENV', 'FLASK_DEBUG', 'FLASK_RUN_PORT', 'PORT', 'SERVER_NAME', 'TEST_PERFORMANCE',
}
DROP_PREFIXES = ('WAREHOUSE_', 'STAGING_', 'SSL_', 'DB_POOL_', 'FILE_SYNC_')

LINE = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=')


def kept_lines(source_text):
    """Líneas del `.env` original que se conservan tal cual (comentarios y líneas en blanco no)."""
    kept = []
    for line in source_text.splitlines():
        match = LINE.match(line)
        if not match:
            continue
        key = match.group(1)
        if key in DROP_EXACT or key.startswith(DROP_PREFIXES):
            continue
        kept.append(line.rstrip())
    return kept


def source_value(source_text, key):
    for line in source_text.splitlines():
        match = LINE.match(line)
        if match and match.group(1) == key:
            value = line.split('=', 1)[1].split(' #')[0].strip()
            return value.strip('\'"')
    return ''


def build(source_text, allow_emails='', port=5002, bind='127.0.0.1', reminders=False, passwords=None):
    """Devuelve (texto de `.env.staging`, texto de `.env.staging.db`). `passwords` permite reutilizar las de una ejecución anterior."""
    passwords = passwords or {}
    root_pw = passwords.get('root') or secrets.token_urlsafe(24)
    db_pw = passwords.get('db') or secrets.token_urlsafe(24)
    redis_pw = passwords.get('redis') or secrets.token_urlsafe(24)
    db_name = source_value(source_text, 'DATABASE_NAME') or 'booking'
    db_user = source_value(source_text, 'DATABASE_USER') or 'booking'
    allow = ','.join(item.strip() for item in allow_emails.split(',') if item.strip())

    app = kept_lines(source_text) + [
        '',
        '# ---- Entorno de pruebas (generado por scripts/staging_env.py; no se versiona) ----',
        'STAGING_MODE=1',
        f'STAGING_EMAIL_ALLOWLIST={allow}',
        'FLASK_ENV=development',
        'FLASK_DEBUG=0',
        'PORT=5000',
        'TRUSTED_PROXIES=1',  # detrás del Apache del servidor, como el secundario real
        f'DATABASE_NAME={db_name}',
        f'DATABASE_USER={db_user}',
        f'DATABASE_PASS={db_pw}',
        'DATABASE_HOST=database',
        'DATABASE_PORT=3306',
        f'REDIS_PASSWORD={redis_pw}',
        'REDIS_HOST=redis',
        'REDIS_PORT=6379',
        f'CELERY_BROKER_URL=redis://:{redis_pw}@redis:6379/0',
        f'CELERY_RESULT_BACKEND=redis://:{redis_pw}@redis:6379/0',
        'WAREHOUSE_ENABLED=True',
        f'WAREHOUSE_DATABASE_URI=mysql+pymysql://{db_user}:{db_pw}@database:3306/booking_dw',
        f'REMINDER_ENABLED={"True" if reminders else "False"}',
        'PURGE_ENABLED=False',
        'FILE_SYNC_ENABLED=False',
        'EMAIL_TEST_MODE=False',
        f'STAGING_PORT={int(port)}',
        f'STAGING_BIND={bind}',
        '',
    ]
    db = [
        f'MYSQL_ROOT_PASSWORD={root_pw}',
        f'MYSQL_DATABASE={db_name}',
        f'MYSQL_USER={db_user}',
        f'MYSQL_PASSWORD={db_pw}',
        '',
    ]
    return '\n'.join(app), '\n'.join(db)


def _write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Genera los ficheros de entorno del modo de pruebas.')
    parser.add_argument('--source', default='.env', help='el .env real del servidor (se lee, nunca se modifica)')
    parser.add_argument('--out', default='docker/.env.staging')
    parser.add_argument('--db-out', default='docker/.env.staging.db')
    parser.add_argument('--allow-email', default='', help='destinatarios (o @dominio) a los que SÍ se entregan emails, separados por comas')
    parser.add_argument('--port', type=int, default=5002)
    parser.add_argument('--bind', default='127.0.0.1', help='IP en la que publica la API de pruebas (127.0.0.1: solo la ve el proxy inverso del propio servidor)')
    parser.add_argument('--reminders', action='store_true', help='REMINDER_ENABLED=True (por defecto apagado)')
    parser.add_argument('--force', action='store_true', help='sobrescribe los ficheros de salida (con contraseñas nuevas)')
    args = parser.parse_args(argv)

    if not os.path.isfile(args.source):
        print(f'ERROR: no existe {args.source}', file=sys.stderr)
        return 1
    for path in (args.out, args.db_out):
        if os.path.exists(path) and not args.force:
            print(f'ERROR: {path} ya existe (usa --force para regenerarlo, o `staging.sh down` para limpiar)', file=sys.stderr)
            return 1
    with open(args.source, encoding='utf-8') as handle:
        source_text = handle.read()
    app_text, db_text = build(source_text, args.allow_email, args.port, args.bind, args.reminders)
    _write_private(args.out, app_text)
    _write_private(args.db_out, db_text)
    print(f'escritos {args.out} y {args.db_out} (permisos 600)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
