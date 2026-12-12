"""Entrada de Celery de los procesos de recordatorios en los tests de servicios (F1.12).

`-A tests.integration.services.worker_app_reminders.celery worker -Q reminders ...` es el `reminder-worker`; con `beat` es el
`reminder-beat`, con el calendario **de producción** (`make_celery_reminders.py`: solo el barrido) pero cada 2 s en vez de cada
`REMINDER_SWEEP_MINUTES` minutos, para no esperar. Como `worker_app.py`, construye la app con ConfigIntegration (el SMTP nunca abre un socket).
"""
import time

from celery import shared_task

from globals import log
from helpers.ReminderSweep import beat_schedule
from tests.integration.services.config_integration import build_app

app = build_app()
celery = app.extensions['celery']

schedule = beat_schedule()
for entry in schedule.values():
    entry['schedule'] = 2.0
celery.conf.beat_schedule = schedule


@shared_task(queue='reminders')
def slow_reminder(seconds):
    """Tarea de prueba que ocupa el worker de recordatorios (simula su saturación)."""
    log('slow_reminder started')  # marca que lee el test: Celery ya no escribe «received» en los logs JSON (#216)
    time.sleep(seconds)
    return 'done'
