"""Lista de teléfonos excluidos de los recordatorios (#177): los que no identifican a un cliente (pruebas, del salón, de relleno).

Ejecutar desde la raíz del repo y en el mismo entorno que la API. Siempre con `--local <id_del_local>`. Lo que escribe pide
`--yes` (o `--dry-run`, que no escribe nada y muestra qué haría):

    python scripts/excluded_phones.py add    --local <id> --reason salon --phone "600 00 00 00" --dry-run
    python scripts/excluded_phones.py add    --local <id> --reason relleno --file telefonos.txt --yes    # un teléfono por línea
    python scripts/excluded_phones.py remove --local <id> --phone 666666666 --yes
    python scripts/excluded_phones.py list   --local <id>

Un teléfono de la lista no cuenta como cliente: no entra en el despliegue gradual (porcentaje, ranking ni inscripciones), no
recibe WhatsApp y su consentimiento se mira solo por reserva. El email sigue igual en modo `all`. No es una baja. Ver
`helpers/ExcludedPhones.py`. Contra producción solo con el dueño, tras aplicar la migración M6 (`docs/migrations/`).
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import ExcludedPhones as ep  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Teléfonos excluidos de los recordatorios.')
    sub = parser.add_subparsers(dest='command', required=True)

    def common(p, writes=True):
        p.add_argument('--local', required=True, help='id del local')
        if writes:
            p.add_argument('--dry-run', action='store_true', help='no escribe nada; muestra qué haría')
            p.add_argument('--yes', action='store_true', help='confirma que se escribe en la BD')

    for name, help_text in (('add', 'añade teléfonos a la lista'), ('remove', 'quita teléfonos de la lista')):
        p = sub.add_parser(name, help=help_text)
        common(p)
        p.add_argument('--phone', action='append', default=[], help='teléfono (se puede repetir)')
        p.add_argument('--file', help='fichero con un teléfono por línea')
        if name == 'add':
            p.add_argument('--reason', required=True, help='motivo, texto libre (test, salon, relleno...)')
    p = sub.add_parser('list', help='lista los teléfonos excluidos')
    common(p, writes=False)
    p.add_argument('--show-phones', action='store_true', help='muestra los teléfonos completos (por defecto, enmascarados)')
    return parser.parse_args(argv)


def collect_phones(args):
    phones = list(args.phone)
    if args.file:
        with open(args.file, encoding='utf-8') as handle:
            phones += [line.strip() for line in handle if line.strip() and not line.lstrip().startswith('#')]
    if not phones:
        raise ep.ExcludedPhoneError('indica al menos un teléfono con --phone o --file')
    return phones


def mask(phone):
    return phone[:2] + '*' * max(0, len(phone) - 5) + phone[-3:] if len(phone) > 5 else '*' * len(phone)


def format_result(result):
    head = 'MODO PRUEBA (no se ha escrito nada)' if result.dry_run else 'Hecho'
    lines = ['%s: %s · local %s' % (head, result.action, result.local_id)]
    if result.action == 'add':
        lines += ['  añadidos %s:        %d' % ('(se añadirían)' if result.dry_run else 'ahora', result.added),
                  '  ya estaban en la lista:  %d' % result.already]
    else:
        lines.append('  %s:   %d' % ('que se quitarían' if result.dry_run else 'quitados', result.removed))
        lines += ['  no estaba en la lista:   %s' % mask(phone) for phone in result.not_listed]
    lines += ['  no es un teléfono:       %s' % mask(phone) for phone in result.unusable]
    return '\n'.join(lines)


def run(args):
    """Ejecuta el comando dentro de un contexto de app ya abierto y devuelve el texto a mostrar."""
    if args.command == 'list':
        rows = ep.list_excluded(args.local)
        lines = ['excluidos en %s: %d' % (args.local, len(rows))]
        lines += ['  %s  %-14s %s' % (phone if args.show_phones else mask(phone), reason, created.strftime('%Y-%m-%d %H:%M'))
                  for phone, reason, created in rows]
        return '\n'.join(lines)
    if not args.dry_run and not args.yes:
        raise ep.ExcludedPhoneError('esto escribe en la BD: añade --dry-run para ver qué haría o --yes para aplicarlo')
    if args.command == 'add':
        result = ep.add(args.local, collect_phones(args), args.reason, args.dry_run)
    else:
        result = ep.remove(args.local, collect_phones(args), args.dry_run)
    return format_result(result)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        try:
            print(run(args))
        except ep.ExcludedPhoneError as e:
            print('Error: %s' % e, file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
