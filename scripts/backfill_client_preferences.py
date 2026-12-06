"""Relleno de `client_preference` (#240): copia la última decisión de recordatorios de cada cliente desde `reminder_consent`.

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa su configuración de BD):

    python scripts/backfill_client_preferences.py --dry-run     # no escribe nada; muestra qué haría
    python scripts/backfill_client_preferences.py               # lotes de 500 con 0,2 s de pausa
    python scripts/backfill_client_preferences.py --batch-size 200 --pause 1 --local <id_del_local>

Es idempotente y se puede repetir: no pisa una preferencia con una decisión igual o más reciente. Antes hay que haber aplicado
`docs/migrations/preferences-M1-client-preference.sql`. La lógica está en `helpers/ClientPreferenceBackfill.py`.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers.ClientPreferenceBackfill import (DEFAULT_BATCH_SIZE, DEFAULT_PAUSE_SECONDS,  # noqa: E402
                                              backfill_client_preferences)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Rellena la preferencia de recordatorios de cada cliente (idempotente).')
    parser.add_argument('--dry-run', action='store_true', help='no escribe nada; solo muestra el resumen')
    parser.add_argument('--batch-size', type=int, default=DEFAULT_BATCH_SIZE, help='clientes por lote (500)')
    parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE_SECONDS, help='segundos entre lotes (0,2)')
    parser.add_argument('--local', default=None, help='limita el relleno a un local (su id)')
    return parser.parse_args(argv)


def format_summary(summary):
    lines = ['MODO PRUEBA (no se ha escrito nada)' if summary.dry_run else 'Relleno terminado',
             '  clientes revisados:        %d' % summary.scanned,
             '  preferencias %s:    %d' % ('que se crearían' if summary.dry_run else 'creadas', summary.created),
             '  preferencias %s: %d' % ('que se sustituirían' if summary.dry_run else 'sustituidas', summary.updated),
             '  sin cambios:               %d' % summary.unchanged,
             '  nunca decidieron:          %d' % summary.no_decision,
             '  lotes:                     %d' % summary.batches]
    return '\n'.join(lines)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        summary = backfill_client_preferences(batch_size=args.batch_size, pause_seconds=args.pause, dry_run=args.dry_run,
                                              local_id=args.local)
    print(format_summary(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
