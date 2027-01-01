# Migraciones SQL versionadas

`migrations/` (Flask-Migrate) está en `.gitignore`, así que el DDL que se aplica en producción vive aquí, un fichero por revisión. Se aplica **el mismo fichero** en cada entorno para que no diverjan las revisiones autogeneradas. El diagrama completo de la base de datos está en [`../db-diagram.puml`](../db-diagram.puml) y su imagen en [`../booking_api_database.png`](../booking_api_database.png). **La imagen se genera desde el `.puml` y se versiona:** al cambiar el esquema (`db/init.sql`, modelos, migraciones) actualiza el `.puml` y regenera la imagen con `plantuml -tpng docs/db-diagram.puml` (sale junto al `.puml` con el nombre del `@startuml`, `booking_api_database.png`), y súbelas en el mismo commit para que no diverjan. La imagen versionada está dibujada con PlantUML 1.2026.10; otra versión (por ejemplo la de un plugin del editor, que puede regenerarla sola al cambiar de rama) dibuja **el mismo diagrama con bytes distintos**, así que ver la imagen como modificada en `git status` no significa que el esquema haya cambiado: compara el contenido antes de subirla.

## Recordatorios de reserva (#133)

| Fichero | Contenido | Depende de |
|---|---|---|
| `reminders-M1-local-reminder-settings.sql` | catálogos `reminder_channel` y `reminder_status` (con sus valores), `local_reminder_settings`, `local_reminder_quiet_hours`, `local_reminder_activation` | — |
| `reminders-M2-client.sql` | `client` | — |
| `reminders-M3-booking.sql` | `booking.client_id`, índices e FK | M2 |
| `reminders-M4-reminder-tables.sql` | `reminder_consent`, `reminder`, `reminder_enrollment`, `blocked_email`, `blocked_phone` | M1, M2 |
| `reminders-M5-unsubscribe-link.sql` | `local_reminder_settings.unsubscribe_link` (enlace de baja del email) | M1 |
| `reminders-M6-excluded-phone.sql` | `local_reminder_excluded_phone` (teléfonos que no identifican a un cliente: pruebas, del salón, de relleno) | — |

Todo es aditivo: el código antiguo del otro servidor ignora lo nuevo. Orden: M1, M2, M3, M4, M5, M6. **M6 va antes de desplegar el código que la lee, en el primario (el secundario comparte la BD).** **No se modifica ninguna tabla existente salvo `booking`**, que gana una sola columna `client_id` (NULL) y dos índices.

### Principios del diseño

- **Sin datos repetidos.** Lo que se puede derivar no se guarda: el local y el cliente de un recordatorio salen de su reserva; el momento de un envío, de bloqueo o de inscripción es `datetime_created`/`datetime_updated` de la fila; la preferencia vigente de un cliente es su última decisión en `reminder_consent`; la frecuencia de un cliente se calcula sobre `booking` cuando hace falta.
- **Sin NULL.** Las tablas nuevas no tienen columnas NULL. Lo opcional vive en tablas propias (la franja de silencio, la marca de activación, el consentimiento): la ausencia de fila significa "no", "sin franja" o "no acepta". La única excepción es `booking.client_id`, que es NULL si la reserva no tiene un teléfono utilizable.
- **Sin valores multivaluados.** El botón de cambiar es un booleano, no una cadena `cancel,update`.
- **Ajustes aparte.** La configuración de recordatorios no engorda `local_settings`: tiene tablas propias, separando lo que edita el dueño de lo que escribe el sistema.
- **Dominios que pueden crecer, en catálogos con FK** (`reminder_channel`, `reminder_status`), como `status` y `weekday`: añadir un canal o estado es un `INSERT`, no un `ALTER` sobre una BD compartida por dos servidores. La clave es el código, así que no hace falta `JOIN`. Los dominios pequeños y fijos (origen de un bloqueo o de una inscripción, modo de despliegue) y los rangos siguen con `CHECK`.
- **Texto del consentimiento.** `local_reminder_settings.consent_text` es el texto de la casilla que recibe el frontend; `reminder_consent.consent_text` guarda una copia del texto vigente al crear la reserva (prueba de lo que aceptó el cliente aunque el local lo cambie después).
- **Botones del mensaje** (cancelar, cambiar) los decide la plantilla del email o de WhatsApp, no un ajuste.
- **Instantes.** Los de reservas son hora local del local, como siempre. `reminder.next_attempt_at` y las marcas `datetime_created` de las tablas nuevas son instantes en UTC. **Excepción: `booking.datetime_created`/`datetime_updated`**, que no son UTC: los triggers `before_insert_booking` y `before_update_booking` los fijan con `NOW()`, la hora de reloj del **servidor de BD** (Madrid en producción; se configura con `DATABASE_TIMEZONE`, que debe coincidir con el `TZ` del contenedor de la base de datos). Los recordatorios los convierten con `ReminderController.booking_created_local` (#162).

### Relleno de clientes (después de aplicar M1–M5)

`booking.client_id` queda a NULL en las reservas existentes. `scripts/backfill_clients.py` crea los `client` y lo rellena (ver su cabecera; lógica en `helpers/ClientBackfill.py`). Se ejecuta en el mismo entorno que la API, desde la raíz del repo:

```
python scripts/backfill_clients.py --dry-run     # no escribe nada: muestra qué haría
python scripts/backfill_clients.py               # lotes de 500 con 0,2 s de pausa
```

Es idempotente (repetirlo no cambia nada), trabaja por lotes con una transacción corta cada uno y deja sin cliente las reservas sin teléfono o con un teléfono que no es un móvil utilizable (las cuenta en el resumen). Ejecutar primero con `--dry-run` y revisar el resumen. No toca el consentimiento: los clientes del relleno son solo identidad. **Tampoco cambia `booking.datetime_updated`**: el trigger `before_update_booking` lo reescribiría con `NOW()` en cada `UPDATE` (en las canceladas es la hora real de la cancelación), así que cada enlace se hace con `SET STATEMENT timestamp=<época del valor antiguo> FOR UPDATE ...`, que fija `NOW()` solo para esa sentencia, y antes de confirmar cada lote se releen las fechas y, si alguna hubiera cambiado, se revierte el lote y se aborta (#169). Si en algún momento hay que actualizar `booking` en masa, hay que tener en cuenta ese trigger.

### Antes de aplicar en producción (la BD la comparten los dos servidores)

**Orden: primero las migraciones, después el código nuevo, en cualquier servidor (también en el secundario).** El modelo `booking` del código nuevo mapea `booking.client_id` (M3) y el ORM lo incluye en **cada** lectura de una reserva: un servidor con el código nuevo y sin esa columna falla en todos los endpoints de reservas, no solo en los de recordatorios. En cambio el código antiguo ignora lo añadido (todo es aditivo), así que aplicar las migraciones antes no afecta al servidor que aún no se ha actualizado.

1. Backup reciente (`docs/db-backups.md`) y horas de baja carga, fuera del horario de apertura.
2. Aplicar con una cuenta de BD con permiso `ALTER`/`CREATE`.
3. Comprobar con `SHOW CREATE TABLE` y que `GET /health` sigue en `ok`.
4. Solo entonces, desplegar el código primero en el secundario y verificar; después en el primario.

Los ficheros usan `IF NOT EXISTS`, así que se pueden reaplicar. La única sentencia que no lo admite es la FK de `booking` (M3): si ya existe, MariaDB devuelve `ERROR 1005 ... errno: 121 "Duplicate key on write or update"`, que se puede ignorar.

## Almacén de datos (#222)

| Fichero | Contenido | Depende de |
|---|---|---|
| `warehouse-M1-schema.sql` | esquema `booking_dw` (generado por `scripts/warehouse_schema_sql.py`) | — |
| `warehouse-M2-booking-indexes.sql` | `booking(datetime_updated, id)` y `booking(worker_id, datetime_init)` | — |

Aditivo. **M2 va en el primario antes de activar el ETL** (el secundario comparte la BD); M1 con una cuenta con DDL y el `GRANT` sobre `booking_dw` para el usuario de la API (ver el encabezado del fichero). Detalle en `docs/warehouse.md`.

## Buscador de clientes (#267)

| Fichero | Contenido | Depende de |
|---|---|---|
| `search-M1-client-search-index.sql` | índice cubriente `booking(worker_id, client_name, client_email, client_id, datetime_init)` | — |

Aditivo y online; el código antiguo lo ignora. **Va antes de desplegar el código que busca** (la BD es compartida). Sin él la búsqueda funciona, pero lee las reservas del local fila a fila.

## Telemetría técnica (#225)

| Fichero | Contenido | Depende de |
|---|---|---|
| `telemetry-M1-schema.sql` | tablas `tel_*` en `booking_dw` (generado por `scripts/telemetry_schema_sql.py`) | `warehouse-M1-schema.sql` |
| `telemetry-M2-views.sql` | vistas `v_tel_*` de solo lectura | `telemetry-M1-schema.sql` |

Aditivas e idempotentes; solo crean tablas y vistas nuevas. **Antes de activar `TELEMETRY_ENABLED`** (en cada servidor). Detalle en `docs/telemetry.md`.

## Ficheros públicos entre servidores (#319)

| Fichero | Contenido | Depende de |
|---|---|---|
| `files-M1-sync.sql` | `file.sha256` y `file.source_url` (admiten NULL) | — |

Aditivo. **Va antes de desplegar el código** (el modelo lee las dos columnas y la BD es compartida). Puesta en marcha en `docs/file-sync.md`.

## Precio por reserva (#340)

| Fichero | Contenido | Depende de |
|---|---|---|
| `prices-M1-service-booking-price.sql` | `service_booking.price` (admite NULL) y el disparador `before_insert_service_booking`, que lo rellena | — |
| `prices-M2-backfill.sql` | precio de las líneas anteriores (arreglo de datos de una vez para los cambios del 01/01/2027) | M1 |

Aditivas. **Van antes de desplegar el código** (el modelo lee la columna y la BD es compartida). Antes de M2, las comprobaciones de su cabecera: un cambio de precio posterior que no esté en el fichero quedaría mal rellenado. M1 crea un disparador: aplicar con una cuenta con permiso `TRIGGER`.

## Orden de aplicación

`order.txt` lista todas las migraciones en el orden en que se aplican; lo usa `scripts/staging.sh` para ensayarlas sobre una réplica de producción (`docs/staging.md`) y `tests/unit/test_staging.py` falla si un `.sql` nuevo no está en la lista.

## Cómo se verifican

Escritos contra el esquema de producción (`local.id` es `CHAR(32)`).

- **En cada ejecución de la suite**, `tests/unit/test_reminder_schema.py` comprueba sobre SQLite que los ficheros coinciden con los modelos (tablas, columnas, UNIQUE, índices y CHECK), que las tablas nuevas no tienen NULL, que las UNIQUE y los CHECK rechazan lo que deben y que el DDL es solo aditivo.
- **En una MariaDB 10.5.19 real** (la misma versión que producción), a mano antes de desplegar: cargar el `db/init.sql` anterior, sembrar datos, aplicar M1–M5, reaplicarlos, comparar el esquema con el de un `db/init.sql` nuevo (columnas, tipos, defectos, índices, FK) y probar un `INSERT` sin las columnas nuevas, las UNIQUE, los CHECK y el `EXPLAIN` de la consulta del barrido con volumen. Estado de esta comprobación: ver la descripción de la PR de F1.2.
