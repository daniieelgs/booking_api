"""Sincronización manual de los ficheros públicos (#319). Ejecutar desde la raíz del repo y en el mismo entorno que la API (en Docker, dentro
del contenedor `worker`, para que los ficheros tengan el usuario correcto).

    python scripts/sync_files.py --dry-run               # informa de lo que haría; no escribe nada
    python scripts/sync_files.py                         # descarga lo que falta o ha cambiado y retira lo borrado (a la papelera)
    python scripts/sync_files.py --register [--dry-run]  # carga inicial: anota huella y origen de los ficheros de ESTE servidor

`--register` se ejecuta una vez, en el servidor que tiene los originales y con `FILE_SYNC_SELF_URL` configurada. Independiente de
`FILE_SYNC_ENABLED` (que gobierna la tarea diaria y la descarga al vuelo). Detalles en docs/file-sync.md.
Código de salida: 0 bien, 1 algún fichero falló o no se pudo ejecutar, 2 mal uso.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import FileSync  # noqa: E402

TITLES = (('registered', 'registrados'), ('downloaded', 'descargados (faltaban)'), ('updated', 'actualizados'),
          ('removed', 'retirados a la papelera'))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Sincronización de ficheros públicos.')
    parser.add_argument('--dry-run', action='store_true', help='solo informa; no escribe nada')
    parser.add_argument('--register', action='store_true', help='carga inicial de huella y origen de los ficheros locales')
    return parser.parse_args(argv)


def format_report(report):
    lines = ['MODO PRUEBA (no se ha cambiado nada)' if report.dry_run else 'Sincronización de ficheros']
    lines.append(f'  estado: {report.status}' + (f' ({report.note})' if report.note else ''))
    lines.append(f'  revisados: {report.checked}, sin cambios: {report.unchanged}')
    for attribute, title in TITLES:
        files = getattr(report, attribute)
        if files:
            lines.append(f'  {title}: {len(files)}')
            lines += [f'    {name}' for name in files]
    for items, title in ((report.skipped, 'omitidos'), (report.failed, 'fallidos')):
        if items:
            lines.append(f'  {title}: {len(items)}')
            lines += [f'    {item["file"]} ({item["reason"]})' for item in items]
    return '\n'.join(lines)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        action = FileSync.register_existing if args.register else FileSync.run_sync
        report = action(dry_run=args.dry_run)
    print(format_report(report))
    return 1 if report.failed or report.status == 'failed' else 0


if __name__ == '__main__':
    sys.exit(main())
