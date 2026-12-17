"""Purga manual de datos caducados (#215). Ejecutar desde la raíz del repo y en el mismo entorno que la API.

    python scripts/purge.py --dry-run                 # cuenta lo que se borraría; no borra ni escribe nada
    python scripts/purge.py --dry-run --step tokens   # solo un paso (se puede repetir): logs reports tokens reminders bookings telemetry redis
    python scripts/purge.py --yes                     # borra de verdad, por lotes

Borra datos: primero siempre `--dry-run`, fuera del horario de reservas, y en el secundario antes que en el primario. Qué se purga y los
plazos: docs/purge.md. Independiente de `PURGE_ENABLED` (que solo gobierna la tarea diaria de Celery). Código de salida: 0 bien, 1 un paso falló, 2 mal uso.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import Purge  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Purga de datos caducados.')
    parser.add_argument('--dry-run', action='store_true', help='solo cuenta; no borra nada')
    parser.add_argument('--yes', action='store_true', help='confirma que se borra de verdad')
    parser.add_argument('--step', action='append', choices=Purge.STEPS, help='limita la purga a ese paso (repetible)')
    args = parser.parse_args(argv)
    if args.dry_run == args.yes:
        parser.error('indica --dry-run (ver qué se borraría) o --yes (borrar), pero no los dos')
    return args


def format_results(results, dry_run):
    lines = ['MODO PRUEBA (no se ha borrado nada)' if dry_run else 'Purga realizada']
    for r in results:
        what = f'{r.found} se borrarían' if dry_run else f'{r.deleted} borrados de {r.found}'
        lines.append(f'  {r.name:<10} {what:<28} {r.seconds:>7.2f} s' + (f'  · {r.note}' if r.note else ''))
    return '\n'.join(lines)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        results = Purge.run_purge(dry_run=args.dry_run, steps=args.step)
    print(format_results(results, args.dry_run))
    return 1 if any(r.note.startswith('error') for r in results) else 0


if __name__ == '__main__':
    sys.exit(main())
