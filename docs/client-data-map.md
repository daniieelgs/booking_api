# Mapa de datos del cliente

Qué tablas y columnas guardan datos de una persona que reserva y qué hace cada tarea con ellos (#218, programa de datos #212). Está en `helpers/ClientDataMap.py`; este documento lo resume. Es solo declarativo: no ejecuta borrados ni exportaciones, eso lo hacen las tareas que lo consumen.

## Quién lo usa

| Tarea | Pregunta al mapa | Issue |
|---|---|---|
| Borrar la reserva a los 18 meses | `entries_with_action('separation', ...)` | #220 |
| Exportar los datos de un cliente (derecho de acceso) | `exportable()` y `entry.export` | #223 |
| Suprimir a un cliente | `entries_with_action('erase', ...)` | #224 |
| Borrar la ficha tras 24 meses sin actividad | `entries_with_action('inactivity', ...)` | #226 |

Cada tabla tiene una regla por tarea: `DELETE` (borrar la fila), `NULL_COLUMNS` (vaciar columnas), `PSEUDONYMIZE` (sustituir por su HMAC y dejar un registro mínimo), `KEEP` (conservar) o `NOT_APPLICABLE`. `KEEP` y `NOT_APPLICABLE` explican siempre el motivo. Una regla `(pendiente)` es una decisión todavía no tomada: lo que consta es un valor prudente (no borrar de más) y la tarea que la decide la cambia.

## Tablas con datos de cliente

| Tabla | Cómo se localiza | Columnas personales | 18 meses | Supresión | 24 meses sin actividad |
|---|---|---|---|---|---|
| `booking` | por `client_id`, o teléfono/correo si es NULL | `client_name`, `client_tlf`, `client_email`, `comment` | Borrar la fila | Borrar la fila | No aplica |
| `client` | por `phone_norm` + `local_id` | `phone_norm` | Conservar | Borrar | Borrar |
| `reminder_enrollment` | por `client_id` | — (solo enlaza) | Conservar | Borrar | Borrar |
| `reminder_consent` | por la reserva (`booking_id`) | — (solo enlaza) | Borrar | Borrar | No aplica |
| `reminder` | por la reserva (`booking_id`) | — (solo enlaza) | No aplica | Borrar | No aplica |
| `service_booking` | por la reserva (`booking_id`) | — (solo enlaza; guarda el precio al reservar) | Borrar | Borrar | No aplica |
| `booking_staff_creation` | por la reserva (`booking_id`) | — (solo enlaza; el peluquero es personal del local, no cliente) | Borrar | Borrar | No aplica |
| `blocked_email` | por `email_norm` + `local_id` | `email_norm` | Conservar | Seudonimizar | Conservar |
| `blocked_phone` | por `phone_norm` + `local_id` | `phone_norm` | Conservar | Seudonimizar | Conservar |
| `local_reminder_excluded_phone` | por `phone_norm` + `local_id` | `phone_norm` | Conservar | Borrar | No aplica |

Notas:

- **La ficha del cliente se borra** (decisión del titular, 07/12), no se anonimiza: sus estadísticas ya están en el almacén, donde su referencia (`client.id`) queda como un número sin nadie detrás. `reminder_enrollment` se borra con ella por cascada.
- **Las listas de bloqueo** se conservan** al suprimir al cliente (como registro seudonimizado) porque honran su baja: sin ellas se le volvería a escribir (política de #224).
- **Las reservas se borran, no se vacían** (decisión del titular, 06/12): los hechos (servicio, hora, duración, importe) ya están en el almacén sin datos personales, y así `booking` no acumula filas con NULL. Solo se borra si el ETL verificó la copia.
- **Las reservas futuras** de un cliente suprimido se cancelan antes de borrarlas (decisión del titular, #224).
- **Los clientes antiguos pueden tener `client_id` NULL** en sus reservas: se localizan por teléfono o correo.
- **La casilla de recordatorios se borra con su reserva** (`reminder_consent`): cada reserva futura trae la suya, con su texto y fecha, y la decisión de una reserva de hace más de 18 meses no cambia ningún envío. **Aplazado (06/12):** una tabla de preferencias por cliente (`client_preference`, #240) no se construye hasta que exista un caso de promociones o fidelización (#238), donde sí es la única prueba de consentimiento; el trabajo hecho queda en la rama `feature/client-preference`.
- **`service_booking` se borra por cascada con su reserva.** #220 le añade `ON DELETE CASCADE` (`retention-M1-booking-purge.sql`); el código del borrado también la borra a mano, por si la migración aún no está aplicada. `reminder`, `reminder_consent` y `booking_staff_creation` ya la tenían.
- Las inscripciones (`reminder_enrollment`) cuelgan del cliente y viven con él.
- Pendientes de añadir cuando existan: las tablas del almacén de datos (#221, #222). Las que lleven la referencia al cliente (`client.id`) son datos **seudónimos** mientras el cliente exista y se desvinculan al borrarlo (#226): deben constar aquí.

## Tablas que parecen de cliente y no lo son

Tienen teléfono, correo o columnas con nombre de cliente pero no son datos de una persona que reserva. Constan en `NOT_CLIENT_DATA` con su motivo.

| Tabla | Por qué no es dato de cliente |
|---|---|
| `local` | Datos del negocio (nombre, teléfono y correo del local) |
| `local_settings` | Contacto público del negocio |
| `smtp_settings` | Credenciales y remitente del negocio |
| `worker` | Empleados: otro interesado, con su propia actividad en el registro de tratamientos |
| `privacy_request` | Registro de solicitudes de acceso y supresión (#223, #224): solo un HMAC del identificador, nunca el correo ni el teléfono en claro |
| `session_token` | Identificadores de sesión; la reserva del token de usuario solo va dentro del JWT |

## Qué pasa al añadir una tabla

El test `tests/unit/test_client_data_map.py` mira el metadata de SQLAlchemy y **falla** si una tabla tiene una columna de teléfono, correo, nombre de cliente (`client_*`) o una clave ajena a `client` o `booking` y no está registrada. Para arreglarlo:

1. Si guarda datos de un cliente: añade una `ClientDataEntry` en `helpers/ClientDataMap.py` con cómo se localiza, sus columnas personales, qué se exporta y qué se hace en cada tarea (con motivo en `KEEP` y `NOT_APPLICABLE`).
2. Si no son datos de un cliente (negocio, empleados, sesión): añádela a `NOT_CLIENT_DATA` con el motivo.
3. Añade la fila a las tablas de este documento (otro test comprueba que cada tabla está mencionada).
4. Si la tabla guarda datos personales, actualiza también el registro de actividades de tratamiento y `docs/retention.md`.

El mismo test comprueba que el mapa no miente: las columnas existen, `NULL_COLUMNS` solo vacía columnas que admiten NULL, la supresión cubre todas las columnas personales, y una entrada de una tabla que ya no existe falla.
