# Purga de datos caducados

Qué se borra, cuándo y cómo se activa, vigila y apaga (#215, dentro del programa de datos #212). El código está en `helpers/Purge.py`; la tarea diaria, en `celery_app/tasks.py` (`purge_expired`); la herramienta manual, en `scripts/purge.py`.

## Qué se purga

| Paso | Qué | Plazo (variable) | Notas |
|---|---|---|---|
| `logs` | Ficheros `app-`, `celery-`, `reminders-` y `error-` `AAAA-MM-DD.jsonl` de `LOG_DIR` | 90 días (`PURGE_LOG_DAYS`, por defecto `LOG_RETENTION_DAYS`) | Por la fecha del nombre (UTC); nunca el de hoy; ignora cualquier otro fichero. Cada servidor purga los suyos |
| `reports` | Informes del frontend ya rotados (`<nombre del informe activo>.AAAAMMDD_HHMMSS.json`, p. ej. `fallback_reports.20261201_040000.json`) y temporales `.tmp` de más de un día | 90 días (`PURGE_REPORT_DAYS`) | El fichero activo no se toca. #217 los guardará uno por entrada; el paso seguirá valiendo por fecha |
| `tokens` | (También: en `privacy_request`, los enlaces de acceso/supresión caducados pierden `token_hash`, `identifier_enc` y `phone_enc` y pasan a `expired`, #223.) Filas de `session_token` cuyo JWT caducó | caducidad + 7 días (`PURGE_TOKEN_GRACE_DAYS`) | Un token revocado ya no tiene fila (se borra al revocarlo). Un token emitido sin caducidad (sin `exp`) se guarda con NULL y nunca se borra. Las filas con `datetime_expires` NULL (anteriores a la columna): las de **local y worker** (vida conocida, 30 días) se borran cuando tienen más de `PURGE_LEGACY_TOKEN_DAYS` (90, siempre más que `EXPIRE_TOKEN` + margen); las de **usuario** (uno por reserva, válido hasta que acaba; no guardan su reserva) se borran si se crearon **antes que la reserva vigente más antigua** menos el margen de 7 días: un token se crea siempre después que su reserva, así que uno anterior no puede ser de ninguna reserva vigente (nunca se toca uno vivo, que quedaría bloqueado). Una reserva vigente con una cita muy lejana retiene ese corte (la nota de `--dry-run` dice la fecha): cancelarla o borrarla lo libera. Las de **admin** (días a medida, con nombre) **no se tocan**. Lo que queda se cuenta en la nota |
| `reminders` | Recordatorios terminales (`sent` y los descartados: `cancelled`, `moved`, `opted_out`, `blocked`, `no_contact`, `too_late`, `abandoned`) | 90 días desde la hora de la cita (`PURGE_REMINDER_DAYS`) | `pending` y `sending` nunca. No guardan datos personales, solo ids |
| `bookings` | **Reservas** cuya cita terminó hace más de 18 meses (#220): se borra la fila entera (nombre, correo, teléfono, comentario) y por cascada `service_booking`, `reminder`, `reminder_consent` y `booking_staff_creation` | `RETENTION_BOOKING_MONTHS` (18); cada local puede cambiarlo en `local_retention_settings`, acotado a `RETENTION_BOOKING_MONTHS_MIN..MAX` (6 a 36) | **Solo borra una reserva cuyo hecho ya esté en el almacén**, sea del mismo local, coincida en estado, inicio y fin, y se copiara después de su última modificación (`verified_for_deletion`); sin `WAREHOUSE_DATABASE_URI` no borra nada, y las no copiadas se cuentan en la nota y se conservan. Los hechos y el cliente (`client`, su preferencia de recordatorios) **no se tocan**. **Apagado por defecto**: la tarea diaria solo lo incluye con `PURGE_BOOKINGS_ENABLED=1`; con `--step bookings` corre siempre |
| `telemetry` | Telemetría técnica (#225): filas de `tel_http_hour`, `tel_booking_hour`, `tel_task_hour`, `tel_queue_hour` y `tel_health_hour` del almacén | 3 años (`TELEMETRY_RETENTION_DAYS`, 1095; suelo de 90 días en código) | Por tramos de un día. Sin datos personales. Entra por defecto solo con `TELEMETRY_ENABLED` (necesita las tablas de `telemetry-M1`); `--step telemetry` corre siempre. `tel_log_offset` no se purga aquí (lo poda la agregación) |
| `redis` | **Solo vigila**: cuenta las claves sin TTL que no son del broker de Celery | — | No borra nada: con `noeviction` y Celery usando claves sin TTL (colas, `unacked`), un borrado a ciegas dejaría sin tareas |

Pendiente (otras issues): la purga de clientes inactivos (#226) y los flujos de exportación y supresión por petición (#223, #224).

## Cómo funciona

- **Idempotente y concurrente**: borra por identificador; los dos servidores pueden lanzarla a la vez.
- **Por lotes**: `PURGE_BATCH` filas (500) por `DELETE`, un commit por lote y `PURGE_PAUSE_MS` (200 ms) de pausa, para no bloquear la tabla en horas de reservas. Tope por ejecución de `PURGE_MAX_SECONDS` (600): lo que falte se purga en la siguiente.
- **Un paso que falla no frena los demás**: sale `purge.failed` (con traceback) y la nota del resultado dice `error: <Tipo>`.
- **Registro sin datos personales**: `purge.step` por paso y `purge.run` de resumen (qué paso, cuántas filas, cuánto tardó). Búscalos con `python scripts/trace.py` o en `app-*.jsonl`.

## Activarla (una vez, tras ensayar)

1. Aplicar **antes de desplegar el código** `docs/migrations/purge-M1-session-token-expiry.sql` (columna `session_token.datetime_expires` + índice; aditiva, idempotente; la BD es compartida) y, para el paso `bookings`, `docs/migrations/retention-M1-booking-purge.sql` (cascada de `service_booking` y tabla `local_retention_settings`).
2. En el **secundario**: `python scripts/purge.py --dry-run` y revisar los recuentos. Después `python scripts/purge.py --yes --step logs` y, si todo cuadra, sin `--step`.
3. Poner `PURGE_ENABLED=1` en el entorno del worker y reiniciar el `worker` y el `beat`. La tarea `purge-expired-data` corre cada día a las `PURGE_HOUR:PURGE_MINUTE` (4:30 hora local) en la cola `default`.
4. Repetir en el primario, en horas de baja carga y con el visto bueno del dueño.

`PURGE_ENABLED` solo gobierna la tarea diaria; el script manual funciona siempre. Apagar = `PURGE_ENABLED=0` y reiniciar `worker`/`beat`.

### Activar el borrado de reservas (#220)

Es distinto de lo anterior: borra datos de clientes, así que tiene interruptor propio y arranca apagado.

1. Aplicar `retention-M1-booking-purge.sql` (ensayarla antes en la réplica de `docs/staging.md`), comprobar que `booking_dw` está en la copia de seguridad (desde #299 entra en el dump nocturno; ver `docs/db-backups.md`; tras el borrado es la única copia de los hechos) y que el ETL del almacén va al día (`python scripts/warehouse_etl.py --dry-run` no debe encontrar reservas pendientes): solo se borra lo ya copiado.
2. `python scripts/purge.py --dry-run --step bookings` y revisar `found` (lo que se borraría) y la nota de «sin copia verificada». Contrastar con una consulta a mano: reservas con `datetime_end` anterior a hoy menos 18 meses.
3. `python scripts/purge.py --yes --step bookings` en el **secundario** (la BD es la misma): confirma con el dueño antes, porque es irreversible salvo restaurar una copia (hasta 35 días).
4. Poner `PURGE_BOOKINGS_ENABLED=1` junto a `PURGE_ENABLED=1` y reiniciar `worker` y `beat`.

El borrado va por lotes de `PURGE_BATCH` con pausa, y respeta `PURGE_MAX_SECONDS`. Apagarlo: `PURGE_BOOKINGS_ENABLED=0` y reiniciar. Una reserva borrada solo se recupera de una copia de seguridad.

## Herramienta manual

```bash
python scripts/purge.py --dry-run                 # cuenta lo que se borraría
python scripts/purge.py --dry-run --step tokens   # un solo paso (repetible); `--step bookings` para las reservas antiguas, `--step telemetry` para la telemetría
python scripts/purge.py --yes                     # borra de verdad
```

Exige `--dry-run` o `--yes` (nunca los dos). Salida 0 bien, 1 si un paso falló.

## Qué vigilar

- `purge.failed` en `error-*.jsonl`: un paso falla y se repite cada día.
- `purge.step` con `note` de «tope de tiempo»: si pasa varios días seguidos, subir `PURGE_MAX_SECONDS` o bajar `PURGE_PAUSE_MS`.
- Nota de `redis` con claves sin TTL inesperadas: alguna clave nueva se escribe sin caducidad; revisar el código que la crea.
- Nota de `tokens` con «sin caducidad conocida que se conservan»: los de admin anteriores a la columna (no bajan a 0 por sí solos) y los de usuario que podrían ser de una reserva vigente. Si la nota dice un corte muy antiguo, busca la reserva vigente más antigua: suele ser una cita lejana o de prueba que retiene el corte. **Cancelarla no lo libera** (una reserva cancelada sigue contando como vigente hasta que pasa su fecha de fin): hay que borrarla de la BD o esperar a esa fecha.
