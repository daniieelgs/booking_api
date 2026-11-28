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

Los ficheros usan `IF NOT EXISTS`, así que se pueden reaplicar. La única sentencia que no lo admite es la FK de `booking` (M3): si ya existe, MariaDB devuelve un error de nombre duplicado que se puede ignorar.

Estos ficheros se han escrito contra el esquema de producción (`local.id` es `CHAR(32)`), pero **no se han podido ejecutar contra una MariaDB real** en el entorno de desarrollo (sin Docker): hay que probarlos en una BD de pruebas antes de producción. `tests/unit/test_reminder_schema.py` comprueba que coinciden con los modelos (tablas, columnas, índices y UNIQUE).
