"""Envía UN email de prueba por el SMTP real de un local, desde el entorno de pruebas (docs/staging.md).

    python scripts/staging_mailtest.py --to yo@dominio.es [--local <id>]

Comprueba que los ajustes SMTP restaurados de producción (usuario, contraseña descifrada con CRYPTO_KEY, proveedor) funcionan. Solo se usa con
STAGING_MODE y solo entrega a STAGING_EMAIL_ALLOWLIST (`send_mail` descarta el resto): si el destinatario no está en la lista, falla antes de enviar.
Código de salida: 0 enviado, 1 no enviado, 2 mal uso.
"""
import argparse
import os
import sys

sys.path.insert(0, os.getcwd())


def main(argv=None):
    parser = argparse.ArgumentParser(description='Email de prueba por el SMTP de un local (solo STAGING_MODE).')
    parser.add_argument('--to', required=True, help='destinatario (debe estar en STAGING_EMAIL_ALLOWLIST)')
    parser.add_argument('--local', default=None, help='id del local (por defecto, el primero con SMTP)')
    args = parser.parse_args(argv)

    # `globals` primero: carga el .env de pruebas (con STAGING_EMAIL_ALLOWLIST) en el entorno, igual que en la API; sin esto la lista llega vacía.
    import globals  # noqa: F401
    from helpers.StagingGuard import email_allowed, is_staging
    if not is_staging():
        print('Solo se ejecuta con STAGING_MODE: en producción enviaría un email real.', file=sys.stderr)
        return 2
    if not email_allowed(args.to):
        print(f'{args.to} no está en STAGING_EMAIL_ALLOWLIST: no se enviaría.', file=sys.stderr)
        return 2

    from app import create_app
    from helpers.EmailController import mail_local_sender
    from models.local_settings import LocalSettingsModel
    app = create_app()
    with app.app_context():
        query = LocalSettingsModel.query
        if args.local:
            query = query.filter_by(local_id=args.local)
        for settings in query.all():
            if settings.smtp_settings.count():
                sent = mail_local_sender(settings, args.to, 'Prueba del entorno de pruebas', 'Email de prueba (STAGING).', 'plain',
                                         settings.local.name)
                print(f'local {settings.local.name}: ' + ('enviado' if sent else 'NO enviado'))
                return 0 if sent else 1
    print('ningún local con ajustes SMTP', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
