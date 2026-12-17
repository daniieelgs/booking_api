# Plazos de conservación de datos

Fuente única de los plazos que aplica el sistema (programa de datos #212, decisión #214). Si un plazo cambia, se cambia aquí, en la variable que lo aplica y en las páginas legales; un texto legal que diga otra cosa que esta tabla es un error.

| Qué | Plazo | Lo aplica | Estado |
|---|---|---|---|
| Reserva (fila de `booking`, con nombre, correo, teléfono y comentario) | 18 meses desde la cita (`RETENTION_BOOKING_MONTHS`; cada local puede cambiarlo en `local_retention_settings`, entre 6 y 36); se borra la fila entera, y solo si sus hechos ya están verificados en el almacén | #220 (`docs/purge.md`, paso `bookings`) | Hecho; apagado hasta activar `PURGE_BOOKINGS_ENABLED` |
| Hechos de cada reserva en el almacén (servicio, hora, duración, importe, estado y referencia al cliente) | Sin límite. Con la referencia al cliente son datos **seudónimos** mientras la ficha del cliente tenga teléfono; al borrar la ficha la referencia queda como un número sin nadie detrás | #221, #222, #226 | Pendiente |
| Ficha del cliente (`client`: teléfono; el nombre vive en la reserva) | Mientras esté activo; se **borra** a los 24 meses sin actividad (configurable por local) o a petición del cliente; sus estadísticas siguen en el almacén | #224, #226 | Pendiente |
| Logs de la API, de Celery y de recordatorios (incluida la IP) | 90 días (`PURGE_LOG_DAYS`) | `docs/purge.md` | Hecho |
| Telemetría técnica (`tel_*` en el almacén: contadores por hora de peticiones, latencias, colas y salud; **sin datos personales**, #225) | **3 años** (`TELEMETRY_RETENTION_DAYS`; suelo de 90 días en código). Decisión del dueño, 17/12/2026 | `docs/purge.md` (paso `telemetry`) | Hecho |
| Informes de error del frontend | 90 días (`PURGE_REPORT_DAYS`) | `docs/purge.md` | Hecho |
| Recordatorios terminales (solo ids y estado) | 90 días desde la cita (`PURGE_REMINDER_DAYS`) | `docs/purge.md` | Hecho |
| Tokens de sesión | Hasta su caducidad + 7 días (`PURGE_TOKEN_GRACE_DAYS`) | `docs/purge.md` | Hecho |
| Copias de seguridad cifradas en el secundario | 35 días | `docs/db-backups.md` | Hecho |
| Dump y binlogs sin cifrar en el primario | 2 dumps y 7 días (más cortos que el plazo declarado) | `docs/db-backups.md` | Hecho |
| Baja de recordatorios (correo normalizado, seudonimizado) | Mientras dure la baja: es la garantía de no volver a escribir. Al suprimir al cliente se conserva solo como HMAC (`hmac:...`) | #224 (`docs/privacy-requests.md`) | Hecho |
| Registro de solicitudes de acceso y supresión (`privacy_request`: solo HMAC del identificador, nunca el correo ni el teléfono en claro) | **Pendiente de decidir** (propuesta: 3 años). El identificador cifrado de un enlace vivo se borra al usarlo o caducar (72 h) | `docs/privacy-requests.md` | Registro hecho (#223); sin purga |
| Caché de la API `/stats` en Redis (incluye los nombres de `top_clients`) | 5 minutos (`STATS_CACHE_TTL_S`); en el AOF de Redis hasta el siguiente *rewrite* | #265 | Aceptado (impacto bajo) |
| Ausencia de una reserva (estado `N` «Ausente») | Como la reserva (18 meses); después solo en el almacén, seudonimizada, hasta 24 meses sin visitas | #249 | Hecho (con la purga de reservas) |
| Origen y creador de una reserva (web, peluquero o dueña; peluquero creador) | Como la reserva (18 meses). En el almacén solo la letra del origen, sin peluquero | #248 | Hecho (con la purga de reservas) |
| Enlaces de un solo uso de acceso o supresión (solo su hash) | 72 horas por defecto, configurable (`PRIVACY_LINK_TTL_HOURS`); el ZIP de acceso se envía al descargar y no se guarda | #223, #224 | Hecho |

Las copias de seguridad contienen los datos hasta 35 días después de que se borren en producción: así se declara al cliente que ejerce su derecho de supresión (#224).
