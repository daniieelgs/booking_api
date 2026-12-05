# Purga de datos caducados

Qué se borra, cuándo y cómo se activa, vigila y apaga (#215, dentro del programa de datos #212). El código está en `helpers/Purge.py`; la tarea diaria, en `celery_app/tasks.py` (`purge_expired`); la herramienta manual, en `scripts/purge.py`.

## Qué se purga

| Paso | Qué | Plazo (variable) | Notas |
|---|---|---|---|
| `logs` | Ficheros `app-`, `celery-`, `reminders-` y `error-` `AAAA-MM-DD.jsonl` de `LOG_DIR` | 90 días (`PURGE_LOG_DAYS`, por defecto `LOG_RETENTION_DAYS`) | Por la fecha del nombre (UTC); nunca el de hoy; ignora cualquier otro fichero. Cada servidor purga los suyos |
| `reports` | Informes del frontend ya rotados (`reports.AAAAMMDD_HHMMSS.json`) y temporales `.tmp` de más de un día | 90 días (`PURGE_REPORT_DAYS`) | El fichero activo no se toca. #217 los guardará uno por entrada; el paso seguirá valiendo por fecha |
| `tokens` | Filas de `session_token` cuyo JWT caducó | caducidad + 7 días (`PURGE_TOKEN_GRACE_DAYS`) | Un token revocado ya no tiene fila (se borra al revocarlo). Un token emitido sin caducidad (sin `exp`) se guarda con NULL y nunca se borra. Las filas con `datetime_expires` NULL (anteriores a la columna): las de **local y worker** (vida conocida, 30 días) se borran cuando tienen más de `PURGE_LEGACY_TOKEN_DAYS` (90, siempre más que `EXPIRE_TOKEN` + margen); las de **usuario** (caducan al acabar su reserva) y las de **admin** (días a medida, con nombre) **no se tocan** y se cuentan en la nota |
| `reminders` | Recordatorios terminales (`sent` y los descartados: `cancelled`, `moved`, `opted_out`, `blocked`, `no_contact`, `too_late`, `abandoned`) | 90 días desde la hora de la cita (`PURGE_REMINDER_DAYS`) | `pending` y `sending` nunca. No guardan datos personales, solo ids |
| `redis` | **Solo vigila**: cuenta las claves sin TTL que no son del broker de Celery | — | No borra nada: con `noeviction` y Celery usando claves sin TTL (colas, `unacked`), un borrado a ciegas dejaría sin tareas |

Pendiente (otras issues): la retención por local (`local_retention_settings`, #220) y la purga de datos del cliente (#220, #224, #226).

## Cómo funciona

- **Idempotente y concurrente**: borra por identificador; los dos servidores pueden lanzarla a la vez.
- **Por lotes**: `PURGE_BATCH` filas (500) por `DELETE`, un commit por lote y `PURGE_PAUSE_MS` (200 ms) de pausa, para no bloquear la tabla en horas de reservas. Tope por ejecución de `PURGE_MAX_SECONDS` (600): lo que falte se purga en la siguiente.
- **Un paso que falla no frena los demás**: sale `purge.failed` (con traceback) y la nota del resultado dice `error: <Tipo>`.
- **Registro sin datos personales**: `purge.step` por paso y `purge.run` de resumen (qué paso, cuántas filas, cuánto tardó). Búscalos con `python scripts/trace.py` o en `app-*.jsonl`.

## Activarla (una vez, tras ensayar)

1. Aplicar **antes de desplegar el código** `docs/migrations/purge-M1-session-token-expiry.sql` (columna `session_token.datetime_expires` + índice; aditiva, idempotente; la BD es compartida).
2. En el **secundario**: `python scripts/purge.py --dry-run` y revisar los recuentos. Después `python scripts/purge.py --yes --step logs` y, si todo cuadra, sin `--step`.
3. Poner `PURGE_ENABLED=1` en el entorno del worker y reiniciar el `worker` y el `beat`. La tarea `purge-expired-data` corre cada día a las `PURGE_HOUR:PURGE_MINUTE` (4:30 hora local) en la cola `default`.
4. Repetir en el primario, en horas de baja carga y con el visto bueno del dueño.

`PURGE_ENABLED` solo gobierna la tarea diaria; el script manual funciona siempre. Apagar = `PURGE_ENABLED=0` y reiniciar `worker`/`beat`.

## Herramienta manual

```bash
python scripts/purge.py --dry-run                 # cuenta lo que se borraría
python scripts/purge.py --dry-run --step tokens   # un solo paso (repetible)
python scripts/purge.py --yes                     # borra de verdad
```

Exige `--dry-run` o `--yes` (nunca los dos). Salida 0 bien, 1 si un paso falló.

## Qué vigilar

- `purge.failed` en `error-*.jsonl`: un paso falla y se repite cada día.
- `purge.step` con `note` de «tope de tiempo»: si pasa varios días seguidos, subir `PURGE_MAX_SECONDS` o bajar `PURGE_PAUSE_MS`.
- Nota de `redis` con claves sin TTL inesperadas: alguna clave nueva se escribe sin caducidad; revisar el código que la crea.
- Nota de `tokens` con «sin caducidad conocida que se conservan»: tokens de usuario o de admin anteriores a la columna. No bajan a 0 por sí solos; si molestan, se pueden revisar a mano.
