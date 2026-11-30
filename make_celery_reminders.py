"""Entrada de Celery del **beat de recordatorios** (F1.12): `celery -A make_celery_reminders.celery beat ...`.

Es la misma app y las mismas tareas que `make_celery.py`, pero su calendario contiene **solo** el barrido de recordatorios
(`reminder_sweep`, en la cola `reminders`). El calendario compartido de `create_app()` sigue teniendo solo lo de siempre (`daily_worker`),
así que dos beats (el de siempre y este) nunca programan la misma tarea dos veces, y un fallo del de recordatorios no toca al otro.

Con `REMINDER_ENABLED` apagado el calendario queda vacío: el beat arranca y no programa nada (es lo que ocurre en el secundario).
`REMINDER_ENABLED` se lee al arrancar: cambiarlo exige reiniciar este beat.
"""
from app import app
from helpers.ReminderSweep import beat_schedule

celery = app.extensions['celery']
celery.conf.beat_schedule = beat_schedule()
