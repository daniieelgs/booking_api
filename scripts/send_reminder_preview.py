"""Envía una vista previa de un correo (por defecto, el recordatorio) a TU dirección, con los datos de una reserva existente (#189).

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa su BD y el SMTP del local), p. ej. dentro del contenedor web:

    python scripts/send_reminder_preview.py --booking 11665 --to tu@correo.com
    python scripts/send_reminder_preview.py --booking 11665 --to tu@correo.com --template private/templates/email/email_reminder.html
    python scripts/send_reminder_preview.py --booking 11665 --to tu@correo.com --dry-run --save-html /tmp/vista.html
    python scripts/send_reminder_preview.py --booking 11665 --to tu@correo.com --page confirmed --real-links

Solo escribe al destino de `--to` (nunca al correo del cliente de la reserva). No crea recordatorios ni toca la reserva. Cada envío
gasta cuota real del proveedor SMTP. Con `--real-links` los botones llevan un token de la reserva y funcionan (se guarda en
`session_token`); sin él llevan un token de relleno y no escribe nada en la BD salvo el contador de cuota. Detalle en
`docs/email-system.md`.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import EmailPreview as ep  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Envía una vista previa de un correo a una dirección de desarrollo.')
    parser.add_argument('--booking', required=True, type=int, help='id de la reserva cuyos datos se usan')
    parser.add_argument('--to', required=True, help='dirección que recibe la prueba (nunca se escribe al cliente de la reserva)')
    parser.add_argument('--page', default='reminder', choices=sorted(ep.PAGES), help='qué correo previsualizar (reminder)')
    parser.add_argument('--template', default=None, help='fichero HTML local que sustituye a la plantilla desplegada en el servidor')
    parser.add_argument('--real-links', action='store_true', help='los botones llevan un token real de la reserva (escribe en session_token)')
    parser.add_argument('--dry-run', action='store_true', help='renderiza y muestra el resumen sin enviar ni gastar cuota')
    parser.add_argument('--save-html', default=None, help='guarda el HTML renderizado en este fichero')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        try:
            print(ep.run_preview(args.booking, args.to, page=args.page, template_path=args.template, real_links=args.real_links,
                                 dry_run=args.dry_run, save_html=args.save_html))
        except ep.PreviewError as e:
            print(f'Error: {e}', file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
