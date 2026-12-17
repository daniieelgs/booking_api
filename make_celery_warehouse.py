"""Entrada de Celery del **beat del almacén de datos** (#222): `celery -A make_celery_warehouse.celery beat ...`.

Misma app y mismas tareas que `make_celery.py`, pero su calendario contiene **solo** el ETL del almacén (`warehouse_etl`, cola `warehouse`),
igual que `make_celery_reminders.py` con los recordatorios: dos beats nunca programan la misma tarea y un fallo del ETL no toca a los demás.
También lleva la **telemetría técnica** (#225: `telemetry_aggregate` y `telemetry_sample`, misma cola) cuando `TELEMETRY_ENABLED` está activo: es independiente
del ETL (el secundario no ejecuta el ETL pero sí agrega sus propios logs). Con ambos apagados (o sin `WAREHOUSE_DATABASE_URI`) el calendario queda vacío:
el beat arranca y no programa nada.
"""
from app import app
from helpers import Telemetry
from helpers.WarehouseEtl import beat_schedule

celery = app.extensions['celery']
celery.conf.beat_schedule = {**beat_schedule(), **Telemetry.beat_schedule()}  # el ETL (WAREHOUSE_ENABLED) y la telemetría (TELEMETRY_ENABLED, #225)
