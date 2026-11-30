"""Despliegue gradual de los recordatorios (F1.9 de #133): lista de clientes a mano y después 25 % -> 50 % -> 100 % por frecuencia.

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa su configuración de BD). Siempre con `--local <id_del_local>`.
Toda operación que escribe pide `--yes` (o `--dry-run`, que no escribe nada y muestra qué haría):

    python scripts/reminder_rollout.py allow    --local <id> --phone 600000000 --phone 600000001 --dry-run
    python scripts/reminder_rollout.py allow    --local <id> --file clientes.txt --yes     # un teléfono por línea
    python scripts/reminder_rollout.py remove   --local <id> --phone 600000000 --yes
    python scripts/reminder_rollout.py list     --local <id>
    python scripts/reminder_rollout.py advance  --local <id> --percent 25 --dry-run
    python scripts/reminder_rollout.py advance  --local <id> --percent 25 --yes
    python scripts/reminder_rollout.py rollback --local <id> --stage 25 --yes
    python scripts/reminder_rollout.py mode     --local <id> all --yes                      # 100 % sin inscripción

Subir el porcentaje solo añade inscripciones; retroceder borra solo las de esa etapa. Ver `helpers/ReminderRollout.py`. Antes hay que
tener la fila del local en `local_reminder_settings` y haber ejecutado `scripts/backfill_clients.py`. Contra producción solo con el dueño.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import ReminderRollout as rr  # noqa: E402
from helpers.ReminderController import CHANNEL_EMAIL, CHANNELS, ROLLOUT_MODES  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Despliegue gradual de los recordatorios.')
    sub = parser.add_subparsers(dest='command', required=True)

    def common(p, writes=True):
        p.add_argument('--local', required=True, help='id del local')
        p.add_argument('--channel', default=CHANNEL_EMAIL, choices=CHANNELS, help='canal (email)')
        if writes:
            p.add_argument('--dry-run', action='store_true', help='no escribe nada; muestra qué haría')
            p.add_argument('--yes', action='store_true', help='confirma que se escribe en la BD')

    for name, help_text in (('allow', 'inscribe a mano a los clientes con esos teléfonos'),
                            ('remove', 'quita la inscripción de esos clientes')):
        p = sub.add_parser(name, help=help_text)
        common(p)
        p.add_argument('--phone', action='append', default=[], help='teléfono (se puede repetir)')
        p.add_argument('--file', help='fichero con un teléfono por línea')
    p = sub.add_parser('list', help='lista los inscritos')
    common(p, writes=False)
    p.add_argument('--show-phones', action='store_true', help='muestra los teléfonos completos (por defecto, enmascarados)')
    p = sub.add_parser('advance', help='inscribe a los más frecuentes hasta el porcentaje y pasa a modo percent')
    common(p)
    p.add_argument('--percent', required=True, type=int, choices=rr.STAGES)
    p = sub.add_parser('rollback', help='retrocede una etapa: baja solo las inscripciones de esa etapa')
    common(p)
    p.add_argument('--stage', required=True, type=int, choices=rr.STAGES)
    p = sub.add_parser('mode', help='cambia el modo del local')
    common(p)
    p.add_argument('mode', choices=ROLLOUT_MODES)
    return parser.parse_args(argv)


def collect_phones(args):
    phones = list(args.phone)
    if args.file:
        with open(args.file, encoding='utf-8') as handle:
            phones += [line.strip() for line in handle if line.strip() and not line.lstrip().startswith('#')]
    if not phones:
        raise rr.RolloutError('indica al menos un teléfono con --phone o --file')
    return phones


def mask(phone):
    return phone[:2] + '*' * max(0, len(phone) - 5) + phone[-3:] if len(phone) > 5 else '*' * len(phone)


def format_result(result):
    head = 'MODO PRUEBA (no se ha escrito nada)' if result.dry_run else 'Hecho'
    lines = ['%s: %s · local %s · canal %s' % (head, result.action, result.local_id, result.channel)]
    if result.action == 'advance':
        lines += ['  clientes del local:        %d' % result.universe, '  dentro de la etapa:        %d' % result.target]
    if result.action in ('allow', 'advance'):
        lines += ['  inscritos %s:        %d' % ('(se añadirían)' if result.dry_run else 'ahora', result.added),
                  '  ya estaban inscritos:      %d' % result.already]
    if result.action in ('remove', 'rollback'):
        lines.append('  inscripciones %s:   %d' % ('que se quitarían' if result.dry_run else 'quitadas', result.removed))
    for phone in result.excluded:
        lines.append('  teléfono excluido (no cuenta como cliente): %s' % mask(phone))
    for phone in result.not_found:
        lines.append('  sin cliente en este local: %s' % mask(phone))
    if result.rollout_mode is not None:
        lines.append('  ajustes del local:         modo %s, porcentaje %s' % (result.rollout_mode, result.rollout_percent))
    return '\n'.join(lines)


def run(args):
    """Ejecuta el comando dentro de un contexto de app ya abierto y devuelve el texto a mostrar."""
    if args.command == 'list':
        rows = rr.list_enrolled(args.local, args.channel)
        lines = ['inscritos en %s (%s): %d' % (args.local, args.channel, len(rows))]
        lines += ['  %s  %-12s %s' % (phone if args.show_phones else mask(phone), source, created.strftime('%Y-%m-%d %H:%M'))
                  for phone, source, created in rows]
        return '\n'.join(lines)
    if not args.dry_run and not args.yes:
        raise rr.RolloutError('esto escribe en la BD: añade --dry-run para ver qué haría o --yes para aplicarlo')
    if args.command == 'allow':
        result = rr.allow(args.local, collect_phones(args), args.channel, args.dry_run)
    elif args.command == 'remove':
        result = rr.remove(args.local, collect_phones(args), args.channel, args.dry_run)
    elif args.command == 'advance':
        result = rr.advance(args.local, args.percent, args.channel, args.dry_run)
    elif args.command == 'rollback':
        result = rr.rollback(args.local, args.stage, args.channel, args.dry_run)
    else:
        result = rr.set_mode(args.local, args.mode, args.dry_run)
    return format_result(result)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        try:
            print(run(args))
        except rr.RolloutError as e:
            print('Error: %s' % e, file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
