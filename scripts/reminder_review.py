"""Revisión agregada de los recordatorios (F1.10 de #133): contadores por local para vigilar un despliegue. SOLO LECTURA.

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa su configuración de BD):

    python scripts/reminder_review.py                      # todos los locales, últimos 30 días
    python scripts/reminder_review.py --local <id> --days 7
    python scripts/reminder_review.py --json               # para otras herramientas

Qué significa cada contador: `helpers/ReminderReview.py` y `docs/reminders.md`. No escribe nada ni envía nada.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import ReminderReview as rv  # noqa: E402

ORDER = ('sent', 'pending', 'retrying', 'sending', 'sending_expired', 'abandoned', 'cancelled', 'moved', 'opted_out', 'blocked',
         'no_contact', 'too_late')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Revisión agregada de los recordatorios (solo lectura).')
    parser.add_argument('--local', default=None, help='limita la revisión a un local (su id)')
    parser.add_argument('--days', type=int, default=rv.DEFAULT_DAYS, help='días de histórico de los estados terminales (30)')
    parser.add_argument('--json', action='store_true', help='salida en JSON')
    return parser.parse_args(argv)


def to_dict(review):
    return {'local_id': review.local_id, 'enabled': review.enabled, 'rollout_mode': review.rollout_mode,
            'rollout_percent': review.rollout_percent,
            'enrollments': {'%s/%s' % key: n for key, n in sorted(review.enrollments.items())},
            'blocked_emails': review.blocked_emails, 'blocked_phones': review.blocked_phones,
            'excluded_phones': review.excluded_phones,
            'reminders': {key: review.reminders.get(key, 0) for key in ORDER}, 'due_now': review.due_now}


def format_review(review, days):
    state = 'sin fila de ajustes (apagado)' if review.enabled is None else \
        '%s · modo %s %s%%' % ('ACTIVADO' if review.enabled else 'apagado', review.rollout_mode, review.rollout_percent)
    lines = ['Local %s: %s' % (review.local_id, state)]
    enrolled = ', '.join('%s %s: %d' % (channel, source, n) for (channel, source), n in sorted(review.enrollments.items()))
    lines.append('  inscritos:        %s' % (enrolled or 'ninguno'))
    lines.append('  bloqueados:       %d emails, %d teléfonos' % (review.blocked_emails, review.blocked_phones))
    lines.append('  excluidos:        %d teléfonos (no cuentan como cliente)' % review.excluded_phones)
    lines.append('  recordatorios (terminales de los últimos %d días; pending y sending, todos):' % days)
    for key in ORDER:
        lines.append('    %-16s %d' % (key, review.reminders.get(key, 0)))
    lines.append('    %-16s %d  (pending y reintentos que ya tocan)' % ('due_now', review.due_now))
    return '\n'.join(lines)


def run(args):
    """Texto a mostrar (dentro de un contexto de app ya abierto)."""
    reviews = rv.review(args.local, args.days)
    if args.json:
        return json.dumps([to_dict(r) for _, r in sorted(reviews.items())], indent=2)
    if not reviews:
        return 'Sin datos de recordatorios.'
    return '\n\n'.join(format_review(r, args.days) for _, r in sorted(reviews.items()))


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        print(run(args))
    return 0


if __name__ == '__main__':
    sys.exit(main())
