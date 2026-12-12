"""Ejecuta el ETL del almacén de datos a mano (#222). Ejecutar desde la raíz del repo y en el mismo entorno que la API.

    python scripts/warehouse_etl.py --dry-run          # cuenta lo pendiente; no escribe nada
    python scripts/warehouse_etl.py                    # una pasada (la primera es el backfill y puede necesitar varias)
    python scripts/warehouse_etl.py --passes 5         # repite hasta 5 pasadas o hasta que no quede nada pendiente

Independiente de `WAREHOUSE_ENABLED` (que solo gobierna la tarea de Celery) pero necesita `WAREHOUSE_DATABASE_URI`. Se usa sobre todo en el
entorno de pruebas (docs/staging.md). Código de salida: 0 bien, 1 falló, 2 mal uso (sin URI).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='ETL del almacén de datos.')
    parser.add_argument('--dry-run', action='store_true', help='solo cuenta; no escribe nada')
    parser.add_argument('--passes', type=int, default=1, help='máximo de pasadas (1); para al no haber reservas pendientes')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    import globals as g
    from helpers import WarehouseEtl

    if not g.WAREHOUSE_DATABASE_URI:
        print('WAREHOUSE_DATABASE_URI no está definido', file=sys.stderr)
        return 2
    app = create_app()
    with app.app_context():
        for number in range(1, max(1, args.passes) + 1):
            stats = WarehouseEtl.run_etl(dry_run=args.dry_run)
            print(f'pasada {number}: ' + json.dumps(stats.summary(), default=str, sort_keys=True))
            if args.dry_run or stats.bookings == 0:
                break
    return 0


if __name__ == '__main__':
    sys.exit(main())
