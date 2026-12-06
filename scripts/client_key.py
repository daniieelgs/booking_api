"""Administración de la clave del `client_key` (#219). Ejecutar desde la raíz del repo y en el mismo entorno que la API.

    python scripts/client_key.py generate-kek     # genera una CLIENT_KEY_KEK nueva (se muestra UNA vez: cópiala al .env y a tu copia segura)
    python scripts/client_key.py init             # crea la primera versión de la clave maestra (exige CLIENT_KEY_KEK)
    python scripts/client_key.py status           # versiones guardadas y si se abren con la CLIENT_KEY_KEK actual
    python scripts/client_key.py rotate           # crea una versión nueva; después hay que recalcular lo que dependa de la anterior
    python scripts/client_key.py rewrap           # cambia la CLIENT_KEY_KEK: abre con CLIENT_KEY_KEK_OLD y cifra con la CLIENT_KEY_KEK nueva
    python scripts/client_key.py retire --below N --yes   # borra las versiones anteriores a N cuando ya nada depende de ellas

Nunca muestra la clave maestra ni teléfonos. `generate-kek` es la única orden que imprime un secreto, a propósito. Procedimientos y qué
hacer si se pierde o se filtra la clave: docs/client-key.md. Código de salida: 0 bien, 1 error de clave, 2 mal uso.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Administración de la clave del client_key.')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('generate-kek', help='genera una CLIENT_KEY_KEK nueva (no toca la BD)')
    sub.add_parser('init', help='crea la primera versión de la clave maestra')
    sub.add_parser('status', help='lista las versiones y comprueba que se abren con la CLIENT_KEY_KEK actual')
    sub.add_parser('rotate', help='crea una versión nueva de la clave maestra')
    sub.add_parser('rewrap', help='vuelve a cifrar la clave maestra con una CLIENT_KEY_KEK nueva (la antigua, en CLIENT_KEY_KEK_OLD)')
    retire = sub.add_parser('retire', help='borra las versiones anteriores a N')
    retire.add_argument('--below', type=int, required=True, help='se conservan N y las posteriores')
    retire.add_argument('--yes', action='store_true', help='confirma el borrado')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    from helpers import ClientKey as ck
    from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException
    from helpers.error.ClientKeyError.KeyVersionExistsException import KeyVersionExistsException

    if args.command == 'generate-kek':
        print(ck.generate_kek())
        print('Ponla en CLIENT_KEY_KEK del .env raíz del primario y guarda una copia fuera del servidor. No se vuelve a mostrar.', file=sys.stderr)
        return 0

    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        try:
            if args.command == 'init':
                if ck.active_version() is not None:
                    print('Ya hay una clave maestra: no se crea otra (usa rotate para cambiarla).')
                    return 2
                print('Creada la versión 1 de la clave maestra (%d).' % ck.create_master_key(version=1))
            elif args.command == 'rotate':
                if ck.active_version() is None:
                    print('Aún no hay clave maestra: usa init.')
                    return 2
                print('Creada la versión %d. Recalcula lo que dependa de la anterior y después retira las antiguas.' % ck.create_master_key(version=ck.active_version() + 1))
            elif args.command == 'rewrap':
                versions = ck.rewrap_all(os.getenv('CLIENT_KEY_KEK_OLD', ''))  # por entorno, nunca por argumento: no queda en el historial de la shell
                print('Re-cifradas las versiones: %s. Ya puedes quitar CLIENT_KEY_KEK_OLD.' % (', '.join(map(str, versions)) or 'ninguna'))
                print('Ojo: esto no cambia la clave maestra. Si la KEK antigua se filtró, haz también rotate y recalcula (docs/client-key.md).')
            elif args.command == 'status':
                rows = ck.versions()
                if not rows:
                    print('Sin clave maestra (usa init).')
                    return 0
                checked = ck.check_versions()
                active = rows[-1].version
                for row in rows:
                    print('  versión %d%s  creada %s  %s' % (row.version, ' (vigente)' if row.version == active else '          ',
                                                           row.datetime_created, 'se abre' if checked[row.version] else 'NO SE ABRE con la CLIENT_KEY_KEK actual'))
                return 0 if all(checked.values()) else 1
            elif args.command == 'retire':
                if not args.yes:
                    print('Indica --yes para borrar las versiones anteriores a %d.' % args.below)
                    return 2
                removed = ck.retire_versions_below(args.below)
                print('Retiradas las versiones: %s' % (', '.join(map(str, removed)) or 'ninguna'))
        except KeyVersionExistsException:
            print('Otro proceso creó esa versión a la vez: no se ha creado ninguna más. Revisa con status.')
            return 2
        except ClientKeyException as e:
            print('Error: %s' % e.message)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
