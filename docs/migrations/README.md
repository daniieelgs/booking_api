# Migraciones SQL versionadas

`migrations/` (Flask-Migrate) está en `.gitignore`, así que el DDL que se aplica en producción vive aquí, un fichero por revisión. Se aplica **el mismo fichero** en cada entorno para que no diverjan las revisiones autogeneradas.

## Recordatorios de reserva (#133)

| Fichero | Contenido | Depende de |
|---|---|---|
| `reminders-M1-local-settings.sql` | Columnas `reminder_*` de `local_settings` | — |
| `reminders-M2-client.sql` | Tabla `client` | — |
| `reminders-M3-booking.sql` | Columnas e índices de `booking`, FK a `client` | M2 |
| `reminders-M4-reminder-tables.sql` | `reminder`, `reminder_enrollment`, `blocked_email`, `blocked_phone` | M2 |

Todo es aditivo: el código antiguo del otro servidor ignora lo nuevo. Orden: M1, M2, M3, M4.

Antes de aplicar en producción (la BD la comparten los dos servidores):

1. Backup reciente (`docs/db-backups.md`) y horas de baja carga, fuera del horario de apertura.
2. Aplicar con una cuenta de BD con permiso `ALTER`/`CREATE`.
3. Comprobar con `SHOW CREATE TABLE` y que `GET /health` sigue en `ok`.
4. Desplegar el código primero en el secundario y verificar; después en el primario.

Los ficheros usan `IF NOT EXISTS`, así que se pueden reaplicar. La única sentencia que no lo admite es la FK de `booking` (M3): si ya existe, MariaDB devuelve `ERROR 1005 ... errno: 121 "Duplicate key on write or update"`, que se puede ignorar.

## Cómo se han verificado

Escritos contra el esquema de producción (`local.id` es `CHAR(32)`) y probados en una **MariaDB 10.5.19 real** (la misma versión que producción):

- Se cargó el `db/init.sql` anterior, se sembraron reservas y ajustes, y M1–M4 se aplicaron sin errores sobre esos datos: las reservas existentes quedan con `reminder_opt_in = 0` y el local queda apagado con los valores por defecto.
- Reaplicarlos es inocuo salvo el error conocido de la FK.
- El esquema resultante coincide con el de un `db/init.sql` nuevo (columnas, tipos, nulabilidad, defectos, índices y claves foráneas con su regla de borrado).
- Un `INSERT` sin las columnas nuevas (el código antiguo del otro servidor) funciona y cae en los valores por defecto.
- Las UNIQUE rechazan duplicados (`reminder` por reserva y hora, aunque cambie el canal; `client`; `blocked_email`) y borrar un cliente deja `client_id` en NULL en reservas y recordatorios, mientras que borrar la reserva borra sus recordatorios.
- `EXPLAIN` de la consulta de candidatas del barrido con 100.000 reservas sintéticas: usa `ix_booking_status_datetime_init` (≈150 filas examinadas frente a ≈99.500 de un escaneo completo sin el índice).

`tests/unit/test_reminder_schema.py` comprueba además, en cada ejecución de la suite, que los ficheros coinciden con los modelos (tablas, columnas, índices y UNIQUE).
