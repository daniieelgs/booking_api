# Plazos de conservación de datos

Fuente única de los plazos que aplica el sistema (programa de datos #212, decisión #214). Si un plazo cambia, se cambia aquí, en la variable que lo aplica y en las páginas legales; un texto legal que diga otra cosa que esta tabla es un error.

| Qué | Plazo | Lo aplica | Estado |
|---|---|---|---|
| Reservas con datos de contacto (nombre, correo, teléfono, comentario) | 12 meses (configurable por local) | #220 | Pendiente |
| Datos de la reserva ya separados de la persona (solo fecha, servicio, profesional) | Sin límite (no identifican a nadie) | #220 | Pendiente |
| `client_key` (identificador seudónimo del cliente, HMAC) | Hasta 24 meses sin visitas | #219, #226 | Pendiente |
| Logs de la API, de Celery y de recordatorios (incluida la IP) | 90 días (`PURGE_LOG_DAYS`) | `docs/purge.md` | Hecho |
| Informes de error del frontend | 90 días (`PURGE_REPORT_DAYS`) | `docs/purge.md` | Hecho |
| Recordatorios terminales (solo ids y estado) | 90 días desde la cita (`PURGE_REMINDER_DAYS`) | `docs/purge.md` | Hecho |
| Tokens de sesión | Hasta su caducidad + 7 días (`PURGE_TOKEN_GRACE_DAYS`) | `docs/purge.md` | Hecho |
| Copias de seguridad cifradas en el secundario | 35 días | `docs/db-backups.md` | Hecho |
| Dump y binlogs sin cifrar en el primario | 2 dumps y 7 días (más cortos que el plazo declarado) | `docs/db-backups.md` | Hecho |
| Baja de recordatorios (correo normalizado, seudonimizado) | Mientras dure la baja: es la garantía de no volver a escribir | #224 | Pendiente |

Las copias de seguridad contienen los datos hasta 35 días después de que se borren en producción: así se declara al cliente que ejerce su derecho de supresión (#224).
