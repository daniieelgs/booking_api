"""Agrega a mano los logs a las tablas `tel_*` (#225): para el primer relleno, para vigilar y para reprocesar un tramo. Lo normal es que lo haga la tarea
de Celery cada pocos minutos; este script usa exactamente el mismo código (`helpers/Telemetry.py`).

Ejecutar desde la raíz del repo y en el mismo entorno que el worker del almacén (usa `WAREHOUSE_DATABASE_URI`, `LOG_DIR` y `SERVER_NAME`):

    python scripts/telemetry_aggregate.py --dry-run              # cuenta lo pendiente, no escribe nada
    python scripts/telemetry_aggregate.py                        # agrega todo lo pendiente (repite pasadas hasta terminar)
    python scripts/telemetry_aggregate.py --reprocess-from 2030-06-01   # recalcula desde ese día (UTC) a partir de los logs

`--reprocess-from` borra las horas de este servidor desde ese día y reinicia sus desplazamientos; se niega si faltan los logs de la API o de Celery de algún día
(retención de 90 días) salvo `--force`, y con `--force` pregunta siempre, aunque pases `--yes`. Repetirlo no duplica nada. Pide confirmación salvo `--yes`.
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

MAX_PASSES = 1000  # tope de seguridad del bucle de «hasta terminar»


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Agrega los logs a las tablas de telemetría (y reprocesa un tramo).')
    parser.add_argument('--dry-run', action='store_true', help='cuenta lo pendiente y no escribe')
    parser.add_argument('--reprocess-from', default=None, metavar='AAAA-MM-DD', help='recalcula desde el comienzo de ese día (UTC)')
    parser.add_argument('--force', action='store_true', help='reprocesa aunque falten logs de algún día (esas horas se pierden)')
    parser.add_argument('--yes', action='store_true', help='no pedir confirmación al reprocesar')
    return parser.parse_args(argv)


def run(args, engine=None, log_dir=None, server=None, known_locals=None, confirm=input):
    import globals as g
    from helpers import Telemetry
    if engine is None:
        from helpers.WarehouseEtl import warehouse_engine
        engine = warehouse_engine()
        if engine is None:
            raise SystemExit('Falta WAREHOUSE_DATABASE_URI: no hay almacén en el que escribir.')
    log_dir, server = log_dir or g.LOG_DIR, server or g.SERVER_NAME
    if known_locals is None:
        known_locals = Telemetry.operational_local_ids()
    out = {}
    if args.reprocess_from:
        since = datetime.date.fromisoformat(args.reprocess_from)
        missing = Telemetry.reprocess_missing(log_dir, since)
        if missing and not args.force:
            out['reprocess'] = 'faltan logs de días que se borrarían y no se pueden recalcular: ' + '; '.join(
                f'{source}: {", ".join(days[:5])}' + ('…' if len(days) > 5 else '') for source, days in missing.items()) + '. Usa --force solo si aceptas perder esas horas.'
            return out
        # Con días sin log (y --force) se pregunta SIEMPRE, aunque se haya pasado --yes: esas horas se pierden para siempre.
        if (missing or not args.yes) and not args.dry_run:
            lost = ' (SE PERDERÁN para siempre las horas de los días sin log: ' + '; '.join(f'{s}: {len(d)} días' for s, d in missing.items()) + ')' if missing else ''
            answer = confirm(f'Se borrarán las horas de {server} desde {since} en las tablas que salen de logs y se recalcularán{lost}. ¿Seguro? [s/N] ')
            if answer.strip().lower() not in ('s', 'si', 'sí', 'y', 'yes'):
                return {'cancelled': True}
        if args.dry_run:
            out['reprocess'] = 'dry-run: no se borra nada'
        else:
            out['reprocess'] = Telemetry.reprocess(engine, log_dir, server, since, force=args.force)
    passes, totals = 0, {'files': 0, 'lines': 0, 'counted': 0, 'skipped': 0, 'bytes_read': 0}
    while passes < MAX_PASSES:
        stats = Telemetry.run_aggregation(engine, log_dir, server, known_locals=known_locals, dry_run=args.dry_run)
        passes += 1
        for key in totals:
            totals[key] += getattr(stats, key)
        if args.dry_run or not stats.pending:
            break
    out.update(passes=passes, **totals, pending=bool(stats.pending))
    return out


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        print(json.dumps(run(args), indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
