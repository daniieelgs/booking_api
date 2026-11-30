"""Relleno de clientes (F1.3 de #133): crea los `client` de las reservas existentes y rellena `booking.client_id`.

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa su configuración de BD):

    python scripts/backfill_clients.py --dry-run          # no escribe nada; muestra qué haría
    python scripts/backfill_clients.py                    # lotes de 500 con 0,2 s de pausa
    python scripts/backfill_clients.py --batch-size 200 --pause 1 --local <id_del_local>

No modifica `booking.datetime_updated` (el trigger de `booking` lo reescribiría; se conserva con `SET STATEMENT timestamp`, ver `helpers/ClientBackfill.py`).
Es idempotente: repetirlo no cambia nada. Antes de la primera ejecución real hay que haber aplicado las migraciones
`docs/migrations/reminders-M1..M4`. La lógica está en `helpers/ClientBackfill.py`.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers.ClientBackfill import DEFAULT_BATCH_SIZE, DEFAULT_PAUSE_SECONDS, backfill_clients  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Crea los clientes de las reservas existentes (idempotente).')
    parser.add_argument('--dry-run', action='store_true', help='no escribe nada; solo muestra el resumen')
    parser.add_argument('--batch-size', type=int, default=DEFAULT_BATCH_SIZE, help='reservas por lote (500)')
    parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE_SECONDS, help='segundos entre lotes (0,2)')
    parser.add_argument('--local', default=None, help='limita el relleno a un local (su id)')
    return parser.parse_args(argv)


def format_summary(summary):
    lines = ['MODO PRUEBA (no se ha escrito nada)' if summary.dry_run else 'Relleno terminado',
             '  reservas revisadas:        %d' % summary.scanned,
             '  reservas enlazadas:        %d' % summary.linked,
             '  clientes %s:         %d' % ('que se crearían' if summary.dry_run else 'creados', summary.clients_created),
             '  sin teléfono:              %d' % summary.no_phone,
             '  teléfono no utilizable:    %d' % summary.invalid_phone,
             '  sin local resoluble:       %d' % summary.no_local,
             '  fechas de modificación sin conservar: %d' % summary.updated_not_preserved,
             '  lotes:                     %d' % summary.batches]
    return '\n'.join(lines)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        summary = backfill_clients(batch_size=args.batch_size, pause_seconds=args.pause, dry_run=args.dry_run,
                                   local_id=args.local)
    print(format_summary(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
