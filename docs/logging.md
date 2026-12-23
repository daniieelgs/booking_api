# Logs: formato, niveles, flujo y reglas

Código: `helpers/StructuredLog.py` (núcleo), `helpers/RequestLogging.py` (una línea por petición y `X-Request-ID`), `celery_app/celery_logging.py` (señales de Celery), `helpers/LogSanitizer.py` (enmascarado), `helpers/LogEvents.py` (catálogo) y `globals.log()` (la función que se llama). Herramienta: `scripts/trace.py`. Tests: `tests/unit/test_structured_log.py`, `test_log_sanitizer.py`, `test_log_traceback.py`, `test_log_events.py`, `test_trace_script.py`, `test_celery_uuid_propagation.py`. Origen: #213, #227 y #216, dentro del programa de datos (#212).

## Formato: JSON Lines

Un objeto JSON por línea, UTF-8, hora en **UTC**. Se lee con `jq`, con `scripts/trace.py` o con cualquier script.

```json
{"ts":"2026-12-04T10:31:07.412Z","level":"INFO","event":"booking.created","msg":"Booking created.","uuid":"9f3c...","service":"api","server_name":"primary","local_id":3,"booking_id":8123,"data":{"source":"public","worker_assigned":true,"services":2}}
{"ts":"2026-12-04T10:31:09.003Z","level":"WARNING","event":"email.retry","msg":"Error sending email. Retrying in 60 seconds.","uuid":"9f3c...","service":"worker","server_name":"primary","local_id":3,"booking_id":8123,"task_id":"a1b2...","retries":1,"data":{"retry_in_s":60},"error":{"type":"SMTPServerDisconnected","message":"Connection unexpectedly closed","stack":"Traceback (most recent call last): ..."}}
```

| Campo | Significado |
|---|---|
| `ts`, `level`, `event`, `msg` | Cuándo, gravedad, nombre del evento (catálogo abajo) y frase corta legible |
| `uuid` | Identificador del **flujo** (ver "Seguir un flujo") |
| `origin_uuid` | En tareas posteriores (recordatorios), el `uuid` de la reserva que las originó |
| `service`, `server_name` | `api`, `worker`, `beat`, `reminder-worker` o `reminder-beat`, y el servidor (`SERVER_NAME`) |
| `local_id`, `booking_id`, `client_id`, `task_id`, `retries` | Identificadores de negocio y de la tarea. Nunca teléfono ni email |
| `method`, `route`, `status`, `duration_ms`, `ip` | Solo en `http.request`. `route` es la **plantilla** (`/api/v1/booking/<int:booking_id>`), nunca la URL real |
| `data` | Extras propios del evento, saneados |
| `error` | `{type, message, stack}`: `stack` es el **traceback completo**, con la cadena de causas, sin truncar y redactado |

Los campos vacíos no se escriben. Para leer un traceback con saltos de línea: `jq -r 'select(.error) | .error.stack' error-2026-12-04.jsonl`.

## Niveles y configuración

| Nivel | Para qué |
|---|---|
| `DEBUG` | Detalle interno para depurar. Apagado en producción |
| `INFO` | Eventos de negocio y una línea por petición |
| `WARNING` | Algo anómalo pero recuperado (reintento, hueco ocupado, 401/403) |
| `ERROR` | Una operación falló (500, email agotado, tarea fallida), con traceback |
| `CRITICAL` | El servicio no puede funcionar |

No hay `TRACE` ni `VERBOSE`. Se configura por entorno (`globals.py`); cambiar un nivel exige reiniciar el contenedor:

| Variable | Por defecto | Qué hace |
|---|---|---|
| `LOG_LEVEL` | `INFO` (o `LOGGING_LEVEL`) | Nivel global |
| `LOG_LEVEL_API`, `LOG_LEVEL_CELERY`, `LOG_LEVEL_REMINDERS` | las del global | Nivel por componente: la API, el worker y el beat de siempre, y los dos de recordatorios. Permite `DEBUG` solo donde hace falta |
| `LOG_FORMAT` | `json` | `json` (servidores) o `text` (desarrollo, legible) para la salida estándar. Los ficheros son siempre JSON |
| `LOG_DIR` | carpeta de `FILENAME_LOG` (`private/logs`) | Dónde se escriben los ficheros |
| `LOG_STDOUT` | `1` | `0` desactiva la salida estándar (los tests lo hacen) |
| `LOG_QUEUE_SIZE` | `10000` | Líneas en cola antes de descartar |
| `LOG_RETENTION_DAYS` | `90` | Días que se conservan (los borra la purga, `docs/purge.md`) |
| `LOG_FILE_UID`, `LOG_FILE_GID` | vacío | Propietario y grupo numéricos de los ficheros. Los contenedores corren como root y el modo es `0640`: sin esto solo root los lee desde el host. Propietario = quien más los usa, grupo = el de la otra persona (`id <usuario>`) |
| `LOG_SERVICE` | detectado | Fuerza el nombre del servicio; normalmente se deduce de cómo arrancó el proceso |

Obsoletas, ya sin efecto: `BACKUP_COUNT_LOG`, `ROTATING_LOG_WHEN`, `MAX_BYTES_LOG`, `LOGGING_FORMAT`, `LOG_NAME`.

## Ficheros

Un fichero **por día y servicio**, en `LOG_DIR`, abierto en modo *append* y **sin renombrar nunca** (varios procesos pueden escribir el mismo fichero sin carreras de rotación; una línea = un `os.write`):

| Fichero | Contenido |
|---|---|
| `app-AAAA-MM-DD.jsonl` | La API |
| `celery-AAAA-MM-DD.jsonl` | El worker y el beat de siempre |
| `reminders-AAAA-MM-DD.jsonl` | El worker y el beat de recordatorios |
| `error-AAAA-MM-DD.jsonl` | `WARNING` o superior de **todos** los servicios, con el traceback. Lo primero que se mira |

Lo que escriben las librerías (Flask, Celery, SQLAlchemy...) pasa por el mismo canal, con el mismo enmascarado, como `lib.<logger>`. Werkzeug y SQLAlchemy solo dejan avisos; los mensajes de "tarea recibida/terminada" de Celery se descartan porque ya salen como `task.*` con más campos. El backup diario (`helpers/Backup.py`) sube los ficheros de ayer (UTC) de los cuatro tipos.

## Seguir un flujo

- **Un `uuid` por flujo**, generado en el servidor al entrar la petición (nunca se acepta uno del cliente). Se devuelve en la cabecera **`X-Request-ID`** de toda respuesta, también de los errores, para que el frontend o el salón puedan citarlo. Se guarda en `booking.uuid_log`.
- **Viaja a Celery solo**: al encolar una tarea se copia a la cabecera del mensaje y la tarea lo recupera (si no viene, como en las del beat, genera uno). La petición, el email y sus reintentos comparten el mismo `uuid`, sin tocar ninguna llamada a `.delay(...)`.
- Las tareas posteriores (recordatorios) tienen su propio `uuid` y llevan `origin_uuid` con el de la reserva.
- Al crearse una reserva, y en la tarea de email, se fijan `booking_id` y `local_id` en el contexto: todas las líneas siguientes del flujo los llevan.

```bash
python scripts/trace.py 9f3c0a...                 # todo lo de un flujo: petición, email, reintentos, errores
python scripts/trace.py 8123                      # toda la vida de la reserva 8123 (también sus recordatorios)
python scripts/trace.py 8123 --errors-only --days 30
python scripts/trace.py 8123 --json | jq .        # las líneas originales
```

`trace.py` solo usa la librería estándar (se puede ejecutar en el servidor), ignora `error-*` para no duplicar y muestra al final un resumen (líneas, flujos, duración, avisos y errores, último evento). Código de salida 1 si no encuentra nada.

## Eventos

Nombre `dominio.accion[.resultado]`. Un evento nuevo se añade a `helpers/LogEvents.py` **y** a esta tabla; un test falla si el código emite uno no catalogado, si queda uno sin usar o si falta aquí. Sin evento propio, la línea sale como `app.message`.

| Evento | Significado y campos |
|---|---|
| `http.request` | Una petición terminada: method, route (plantilla), status, duration_ms, ip, local_id. Una por petición. `data` lleva además `response_bytes` y, si la petición consultó la BD, `db_ms` y `db_queries` (tiempo y número de consultas; nunca el texto de la consulta). La agregación de telemetría (`docs/telemetry.md`) lee de aquí. |
| `http.error` | Excepción no controlada en un handler (500), con el traceback completo en error.stack. |
| `booking.created` | Reserva creada (data: source=public|backoffice, worker_assigned, services). |
| `booking.confirmed` | La reserva pasa a confirmada. |
| `booking.cancelled` | La reserva pasa a cancelada. |
| `booking.pending` | La reserva pasa a pendiente. |
| `booking.status_changed` | La reserva cambia a un estado sin evento propio. |
| `booking.done` | La reserva se marca como hecha porque su hora de fin ya pasó. |
| `booking.absent_marked` | Una reserva se marca como ausente (el cliente no se presentó). Datos: `worker_id` de quien la marca (`null` = la dueña), sin datos personales. |
| `booking.absent_unmarked` | Se deshace la marca de ausente (vuelve a confirmada o hecha). Datos: `worker_id` de quien lo deshace. |
| `booking.slot_conflict` | No se pudo reservar el hueco (data: layer=redis_lock|database). |
| `booking.lock_wait` | El local está ocupado y se reintenta el candado de reservas (solo DEBUG). |
| `booking.lock_waited` | La reserva tuvo que esperar al candado del local y lo consiguió (data: waited_ms, attempts). Solo si esperó; alimenta la telemetría (#225). |
| `booking.lock_timeout` | El local siguió ocupado hasta agotar el tiempo de espera del candado. |
| `email.enqueued` | Email de reserva encolado en Celery (data: type=confirmed|cancelled|updated). |
| `email.sent` | El servidor SMTP aceptó el email (data: smtp_host). |
| `email.staging_blocked` | Modo de pruebas (STAGING_MODE): email no entregado porque el destinatario no está en STAGING_EMAIL_ALLOWLIST. |
| `email.smtp_failed` | El envío SMTP falló en este intento (con traceback). |
| `email.retry` | El envío falló y se reintentará (retries, retry_in_s). |
| `email.failed` | El email no pudo enviarse y se agotaron los reintentos. |
| `email.skipped` | Una copia de la tarea no envía (data: reason=already_sent|attempt_done|claimed_by_other). |
| `reminder.sent` | Recordatorio enviado (data: reminder_id, attempt). |
| `reminder.skipped` | Recordatorio descartado en la revalidación (data: reason). |
| `reminder.failed` | Intento de recordatorio fallido (data: outcome=failed|abandoned). |
| `reminder.claim_expired` | Se envió pero el claim había caducado y la fila no se cerró. |
| `reminder.sweep` | Resumen de una pasada del barrido de recordatorios. |
| `auth.login` | Inicio de sesión correcto de un local o worker (local_id, data: worker_id). |
| `auth.login_failed` | Inicio de sesión rechazado (data: reason). |
| `health.degraded` | GET /health no devolvió ok (data: health, database, redis, worker). |
| `task.started` | Una tarea empieza (solo DEBUG). Lleva el uuid de la petición que la encoló. |
| `task.finished` | Una tarea termina (duration_ms, data: task, state). |
| `task.failed` | Una tarea falla (con traceback completo). |
| `task.retry` | Una tarea se reintentará. |
| `backup.logs` | Se sube a la API de backup el fichero de log de ayer (data: file). |
| `privacy.request_accepted` | Solicitud pública aceptada y encolada (data: kind). La respuesta es la misma haya o no datos. |
| `privacy.request_ignored` | Solicitud descartada sin trabajo: campo trampa relleno o local desconocido (data: kind). |
| `privacy.request_no_data` | No había datos asociados al correo: se registra y no se envía nada (data: kind). |
| `privacy.link_sent` | Enlace de un solo uso enviado (data: kind, request_id). |
| `privacy.link_failed` | No se pudo enviar el enlace; queda inutilizado y la tarea reintenta (data: kind, request_id). |
| `privacy.rate_limited` | Solicitud rechazada por el límite de peticiones (data: kind, bucket=privacy-ip\|privacy-id). |
| `privacy.rate_limit_unavailable` | El limitador no pudo hablar con Redis: se rechaza la solicitud. |
| `privacy.not_configured` | Las solicitudes públicas están activas pero falta PRIVACY_HMAC_KEY, o un local pidió un enlace sin tener configurada su página de privacidad (data: local_id, kind). |
| `privacy.link_unreadable` | Un enlace no se pudo descifrar (¿CRYPTO_KEY cambiada?): se trata como inválido (data: request_id). |
| `privacy.erasure_done` | Se suprimieron los datos de una persona (data: bookings, cancelled_future, clients, blocklist_pseudonymized, excluded_phones, notices_failed, warehouse). |
| `privacy.erasure_notice_failed` | No se pudo enviar el aviso de cancelación de una reserva futura suprimida; la supresión sigue (data: booking_id). |
| `privacy.erasure_warehouse_failed` | No se pudo copiar o marcar en el almacén al suprimir; la supresión sigue (las estadísticas de esas reservas pueden quedar incompletas). |
| `privacy.blocklist_unverifiable` | Hay bajas de recordatorios seudonimizadas y este proceso no tiene PRIVACY_HMAC_KEY: se trata a todos como bloqueados (data: local_id). Configurar la clave. |
| `privacy.report_delivered` | Se entregó el informe de acceso tras consumir el enlace (data: request_id). |
| `privacy.report_failed` | Falló la generación del informe; el enlace se devolvió a su estado (data: request_id). |
| `privacy.admin_report` | Un administrador generó el informe de una persona (data: request_id, via=email\|phone). |
| `client.searched` | Una búsqueda de clientes (data: role=L\|W, worker_id de quien busca, field=name\|email\|phone, query_length, results, more; duration_ms). Sin el texto buscado. |
| `client.viewed` | Se abrió la ficha de un cliente (client_id; data: role=L\|W, worker_id de quien la abre, results; duration_ms). |
| `client.search_failed` | Falló la BD al buscar o abrir un cliente (data: what=search\|view, role, error_type). Sin `error` ni traceback: el mensaje de la BD llevaría el texto buscado. |
| `client.search_rate_limited` | Búsqueda rechazada por el límite de peticiones de la sesión (data: role). |
| `ratelimit.limited` | Petición rechazada (429) por el límite por IP o el techo anti-flood (`bucket: ip-flood`; data: bucket, retry_after). Una línea por IP, cubo y minuto. |
| `ratelimit.would_limit` | Modo `log` del límite por IP: se habría rechazado, pero se dejó pasar (misma data). |
| `booking.contact_limit` | Reserva pública rechazada por el tope de reservas activas por teléfono o correo (sin datos del contacto). |
| `ratelimit.unavailable_open` | El limitador no pudo hablar con Redis y dejó pasar la petición (endpoints autenticados sin envío de correo). |
| `file_sync.run` | Resumen de una sincronización de ficheros públicos (data: outcome, note, dry_run, checked, unchanged, downloaded, updated, removed, skipped, failed). |
| `file_sync.downloaded` | Se descargó al vuelo un fichero registrado que faltaba en este servidor (local_id; data: file). |
| `file_sync.download_failed` | No se pudo descargar o verificar un fichero de su servidor de origen; se conserva lo que haya (local_id; data: file, reason). |
| `file_sync.removed` | Un fichero que ya no está en la base de datos se movió a la papelera (local_id; data: file). |
| `file_sync.write_failed` | No se pudo escribir o mover un fichero público, con traceback (local_id; data: file). |
| `file_sync.query_failed` | No se pudo leer la lista de ficheros: la sincronización no tocó nada. |
| `file_sync.registered` | Carga inicial de huella y origen (data: dry_run, checked, registered, failed). |
| `file_sync.disabled` | La tarea diaria de sincronización se omitió porque FILE_SYNC_ENABLED está apagado. |
| `purge.step` | Un paso de la purga terminó (data: step, dry_run, found, deleted, seconds, note). |
| `purge.run` | Resumen de una ejecución de la purga (data: steps, dry_run, found, deleted, seconds). |
| `purge.failed` | Un paso de la purga falló, con traceback; los demás pasos siguen (data: step). |
| `purge.disabled` | La tarea diaria de purga se omitió porque PURGE_ENABLED está apagado. |
| `telemetry.aggregated` | Una pasada de la agregación de telemetría terminó (duration_ms; data: files, lines, counted, skipped, bytes_read, pending, dry_run). |
| `telemetry.failed` | Falló la agregación o el muestreo de telemetría (data: what=aggregate\|sample), con traceback; la siguiente pasada continúa donde estaba. |
| `telemetry.sample_failed` | No se pudo medir una muestra de telemetría (data: what=queues); el resto de la muestra se guarda. |
| `telemetry.log_reset` | Un fichero de log es más pequeño de lo ya leído (lo sustituyeron o truncaron): se vuelve a leer desde el principio (data: log_file). |
| `telemetry.log_dir_missing` | LOG_DIR no existe (montaje caído o ruta equivocada): no se agrega nada ni se poda ningún desplazamiento. |
| `telemetry.disabled` | La tarea de telemetría se omitió porque TELEMETRY_ENABLED está apagado o falta WAREHOUSE_DATABASE_URI. |
| `warehouse.done` | Una ejecución del ETL del almacén terminó (data: bookings, reminders, batches, days_rebuilt, reconciled_deleted, periods_frozen, backfill, duration_ms). |
| `warehouse.failed` | El ETL del almacén falló, con traceback; la siguiente ejecución continúa desde la última marca confirmada. |
| `warehouse.disabled` | La tarea del ETL se omitió porque WAREHOUSE_ENABLED está apagado. |
| `stats.served` | Una consulta de estadísticas servida (data: kind=dashboard\|query\|catalog, sections o group_by, cache=HIT\|MISS\|BYPASS, duration_ms). Nunca lleva nombres de cliente. |
| `stats.unavailable` | El almacén no respondió a una consulta de estadísticas (con traceback); la API contesta 503 sin tocar la BD operacional. |
| `log.dropped` | La cola de logs se llenó y se descartaron líneas (data: dropped). |
| `app.exception` | Excepción capturada y tratada en el código, con su traceback (error.stack). |
| `app.message` | Mensaje sin evento propio (por defecto). |

## Reglas para cualquier `log(...)` nuevo

```python
log('Reserva creada', event='booking.created', booking_id=b.id, local_id=l.id, source='public')
log('Error enviando', level='ERROR', event='email.failed', error=exc)   # error= la excepción: el traceback sale solo
```

- Usa `event=` con un nombre del catálogo. Los argumentos con nombre `booking_id`, `local_id`, `client_id`, `task_id`, `retries`, `duration_ms`, `status`, `origin_uuid` son campos de primer nivel; cualquier otro va en `data`.
- **Nunca** credenciales (`Authorization`, cookies, JWT, contraseñas, usuario SMTP) ni datos personales (nombre, email, teléfono, comentario). Identifica con `booking_id`, `client_id`, `local_id`. Si hay que mostrar un email, `helpers.LogSanitizer.mask_email(x)`; un teléfono, `mask_phone(x)`.
- No pases `uuid=` si estás dentro de una petición o una tarea: se hereda. Pásalo solo en código que corre fuera de ellas.
- El nivel es una decisión de quien llama: `WARNING` para lo recuperado, `ERROR` para una operación que falló.

## Red de seguridad y datos personales

El cuerpo de una petición no se vuelca nunca (la línea `http.request` guarda método, ruta-plantilla, estado, duración, `ip`, si traía credencial y el tamaño). Solo se registra el mensaje de las respuestas de error (>= 400), redactado. Todo mensaje, `data` y traceback pasa por `redact_text()` al formatear, aunque lo escriba un `log(...)` mal hecho o una librería: enmascara emails (`j***@example.com`), teléfonos (`+** *** ** ** 03`), JWT, `Bearer ...` y valores de `password=`, `token=`, `secret=`, `api_key=`. Las rutas no reconocidas (404 de bots) se registran como `unmatched`, sin la URL. La dirección IP (`ip`) es un dato personal: consta en la política de privacidad como dato técnico con plazo de 90 días.

## Rendimiento y robustez

- La petición **no escribe en disco ni formatea**: solo encola. Un hilo da formato y escribe.
- Cola acotada: si se llena (`LOG_QUEUE_SIZE`) se descarta la línea y se anota `log.dropped`; la API nunca se bloquea por el log.
- Seguro ante `fork` (Apache, Celery prefork): el proceso hijo reconstruye su cola y su hilo.
- Un fallo del log nunca rompe una reserva: `log()` no lanza.
- La redacción es lineal en el tamaño del texto (hay un test de regresión: una versión anterior era cuadrática y atascaba el hilo con una cadena larga).

## Investigar sin datos personales

Busca por `uuid` (cabecera `X-Request-ID` o `booking.uuid_log`), por `booking_id` o por la hora, no por email ni teléfono. Para saber qué reserva es de un cliente, consulta la BD. Los logs anteriores a #213 pueden contener datos en claro: se tratan fuera del repo (#119) y caducan con la purga (#215).

## Despliegue y compatibilidad

- Ya no se escribe `private/logs/app.log` en texto plano: cualquier script o comando que lo leyera debe usar los ficheros nuevos o `scripts/trace.py`. La salida de `docker logs` pasa a ser JSON (`LOG_FORMAT=text` para verla legible).
- El código va montado por bind: tras el `git pull` hay que reiniciar web, worker, beat y los dos contenedores de recordatorios. Desplegar primero en el secundario y comprobar que aparecen `app-*`, `celery-*` y `reminders-*`.
- Celery deja de reemplazar el logger raíz (`worker_hijack_root_logger=False`) para que todo salga por este canal.
- Las líneas antiguas `REQUEST |`/`RESPONSE |` desaparecen: la información de cada petición está en `http.request`.
