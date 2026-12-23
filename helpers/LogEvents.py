"""Catálogo de eventos de log (#216). Nombre `dominio.accion[.resultado]` -> qué significa y qué campos lleva.

`tests/unit/test_log_events.py` falla si el código emite un `event='...'` que no está aquí, o si aquí queda un evento que ya no existe.
Un evento nuevo se añade aquí y en `docs/logging.md` a la vez. Los campos de primer nivel (`booking_id`, `local_id`, `client_id`,
`task_id`, `retries`, `duration_ms`, `status`...) están descritos en `helpers/StructuredLog.py`; el resto va en `data`.
Los eventos sin nombre propio salen como `app.message`, y los de librerías (Flask, Celery...) como `lib.<logger>`.
"""

EVENTS = {
    # HTTP
    'http.request': 'Una petición terminada: method, route (plantilla), status, duration_ms, ip, local_id. Una por petición.',
    'http.error': 'Excepción no controlada en un handler (500), con el traceback completo en error.stack.',

    # Reservas
    'booking.created': 'Reserva creada (data: source=public|backoffice, worker_assigned, services).',
    'booking.confirmed': 'La reserva pasa a confirmada.',
    'booking.cancelled': 'La reserva pasa a cancelada.',
    'booking.pending': 'La reserva pasa a pendiente.',
    'booking.status_changed': 'La reserva cambia a un estado sin evento propio.',
    'booking.done': 'La reserva se marca como hecha porque su hora de fin ya pasó.',
    'booking.absent_marked': 'Una reserva se marca como ausente (el cliente no se presentó). Datos: worker_id de quien la marca (None = la dueña), sin datos personales.',
    'booking.absent_unmarked': 'Se deshace la marca de ausente de una reserva (vuelve a confirmada o hecha). Datos: worker_id de quien lo deshace (None = la dueña).',
    'booking.slot_conflict': 'No se pudo reservar el hueco (data: layer=redis_lock|database).',
    'booking.lock_wait': 'El local está ocupado y se reintenta el candado de reservas (solo DEBUG).',
    'booking.lock_waited': 'La reserva tuvo que esperar al candado del local y lo consiguió (data: waited_ms, attempts). Solo si esperó; alimenta la telemetría (#225).',
    'booking.lock_timeout': 'El local siguió ocupado hasta agotar el tiempo de espera del candado.',

    # Email
    'email.enqueued': 'Email de reserva encolado en Celery (data: type=confirmed|cancelled|updated).',
    'email.sent': 'El servidor SMTP aceptó el email (data: smtp_host).',
    'email.staging_blocked': 'Modo de pruebas (STAGING_MODE): email no entregado porque el destinatario no está en STAGING_EMAIL_ALLOWLIST.',
    'email.smtp_failed': 'El envío SMTP falló en este intento (con traceback).',
    'email.retry': 'El envío falló y se reintentará (retries, retry_in_s).',
    'email.failed': 'El email no pudo enviarse y se agotaron los reintentos.',
    'email.skipped': 'Una copia de la tarea no envía (data: reason=already_sent|attempt_done|claimed_by_other).',

    # Recordatorios (origin_uuid = uuid de la reserva que los originó)
    'reminder.sent': 'Recordatorio enviado (data: reminder_id, attempt).',
    'reminder.skipped': 'Recordatorio descartado en la revalidación (data: reason).',
    'reminder.failed': 'Intento de recordatorio fallido (data: outcome=failed|abandoned).',
    'reminder.claim_expired': 'Se envió pero el claim había caducado y la fila no se cerró.',
    'reminder.sweep': 'Resumen de una pasada del barrido de recordatorios.',

    # Autenticación y salud
    'auth.login': 'Inicio de sesión correcto de un local o worker (local_id, data: worker_id).',
    'auth.login_failed': 'Inicio de sesión rechazado (data: reason).',
    'health.degraded': 'GET /health no devolvió ok (data: health, database, redis, worker).',

    # Celery (celery_app/celery_logging.py)
    'task.started': 'Una tarea empieza (solo DEBUG). Lleva el uuid de la petición que la encoló.',
    'task.finished': 'Una tarea termina (duration_ms, data: task, state).',
    'task.failed': 'Una tarea falla (con traceback completo).',
    'task.retry': 'Una tarea se reintentará.',

    # Backup
    'backup.logs': 'Se sube a la API de backup el fichero de log de ayer (data: file).',

    # Purga de datos caducados (helpers/Purge.py)
    # Derechos de acceso y supresión (#223, #224): sin correo ni teléfono, solo ids y resultado
    'privacy.request_accepted': 'Solicitud pública aceptada y encolada (data: kind). La respuesta es la misma haya o no datos.',
    'privacy.request_ignored': 'Solicitud descartada sin trabajo: campo trampa relleno o local desconocido (data: kind).',
    'privacy.request_no_data': 'No había datos asociados al correo: se registra y no se envía nada (data: kind).',
    'privacy.link_sent': 'Enlace de un solo uso enviado (data: kind, request_id).',
    'privacy.link_failed': 'No se pudo enviar el enlace; queda inutilizado y la tarea reintenta (data: kind, request_id).',
    'privacy.rate_limited': 'Solicitud rechazada por el límite de peticiones (data: kind, bucket=privacy-ip|privacy-id).',
    'privacy.rate_limit_unavailable': 'El limitador no pudo hablar con Redis: se rechaza la solicitud.',
    'privacy.not_configured': 'Las solicitudes públicas están activas pero falta PRIVACY_HMAC_KEY, o un local pidió un enlace sin tener configurada su página de privacidad (data: local_id, kind).',
    'privacy.link_unreadable': 'Un enlace no se pudo descifrar (¿CRYPTO_KEY cambiada?): se trata como inválido (data: request_id).',
    'privacy.erasure_done': 'Se suprimieron los datos de una persona (data: bookings, cancelled_future, clients, blocklist_pseudonymized, excluded_phones, notices_failed, warehouse).',
    'privacy.erasure_notice_failed': 'No se pudo enviar el aviso de cancelación de una reserva futura suprimida; la supresión sigue (data: booking_id).',
    'privacy.erasure_warehouse_failed': 'No se pudo copiar o marcar en el almacén al suprimir; la supresión sigue (las estadísticas de esas reservas pueden quedar incompletas).',
    'privacy.blocklist_unverifiable': 'Hay bajas de recordatorios seudonimizadas y este proceso no tiene PRIVACY_HMAC_KEY: se trata a todos como bloqueados (data: local_id). Configurar la clave.',
    'privacy.report_delivered': 'Se entregó el informe de acceso tras consumir el enlace (data: request_id).',
    'privacy.report_failed': 'Falló la generación del informe; el enlace se devolvió a su estado (data: request_id).',
    'privacy.admin_report': 'Un administrador generó el informe de una persona (data: request_id, via=email|phone).',
    # Buscador de clientes del backoffice (#267): consultan datos personales; nunca llevan el texto buscado
    'client.searched': 'Una búsqueda de clientes (data: role=L|W, worker_id de quien busca, field=name|email|phone, query_length, results, more; duration_ms). Sin el texto buscado.',
    'client.viewed': 'Se abrió la ficha de un cliente (client_id; data: role=L|W, worker_id de quien la abre, results; duration_ms).',
    'client.search_failed': 'Falló la BD al buscar o abrir un cliente (data: what=search|view, role, error_type). Sin `error` ni traceback: el mensaje de la BD llevaría el texto buscado.',
    'client.search_rate_limited': 'Búsqueda rechazada por el límite de peticiones de la sesión (data: role).',
    'booking.contact_limit': 'Reserva pública rechazada por el tope de reservas activas por teléfono o correo (sin datos del contacto).',
    'ratelimit.limited': 'Petición rechazada (429) por el límite por IP o el techo anti-flood (`bucket: ip-flood`; data: bucket, retry_after). Una línea por IP, cubo y minuto.',
    'ratelimit.would_limit': 'Modo `log` del límite por IP: se habría rechazado, pero se dejó pasar (data: bucket, method, retry_after).',
    'ratelimit.unavailable_open': 'El limitador no pudo hablar con Redis y dejó pasar la petición (endpoints autenticados sin envío de correo).',

    # Sincronización de ficheros públicos entre servidores (#319)
    'file_sync.run': 'Resumen de una sincronización (data: outcome, note, dry_run, checked, unchanged, downloaded, updated, removed, skipped, failed).',
    'file_sync.downloaded': 'Se descargó al vuelo un fichero registrado que faltaba en este servidor (local_id; data: file).',
    'file_sync.download_failed': 'No se pudo descargar o verificar un fichero de su servidor de origen; se conserva lo que haya (local_id; data: file, reason).',
    'file_sync.removed': 'Un fichero que ya no está en la base de datos se movió a la papelera (local_id; data: file).',
    'file_sync.write_failed': 'No se pudo escribir o mover un fichero público, con traceback (local_id; data: file).',
    'file_sync.query_failed': 'No se pudo leer la lista de ficheros: la sincronización no tocó nada.',
    'file_sync.registered': 'Carga inicial de huella y origen (data: dry_run, checked, registered, failed).',
    'file_sync.disabled': 'La tarea diaria de sincronización se omitió porque FILE_SYNC_ENABLED está apagado.',

    'purge.step': 'Un paso de la purga terminó (data: step, dry_run, found, deleted, seconds, note).',
    'purge.run': 'Resumen de una ejecución de la purga (data: steps, dry_run, found, deleted, seconds).',
    'purge.failed': 'Un paso de la purga falló, con traceback; los demás pasos siguen (data: step).',
    'purge.disabled': 'La tarea diaria de purga se omitió porque PURGE_ENABLED está apagado.',

    # Almacén de datos
    'telemetry.aggregated': 'Una pasada de la agregación de telemetría terminó (duration_ms; data: files, lines, counted, skipped, bytes_read, pending, dry_run).',
    'telemetry.failed': 'Falló la agregación o el muestreo de telemetría (data: what=aggregate|sample), con traceback; la siguiente pasada continúa donde estaba.',
    'telemetry.sample_failed': 'No se pudo medir una muestra de telemetría (data: what=queues); el resto de la muestra se guarda.',
    'telemetry.log_reset': 'Un fichero de log es más pequeño de lo ya leído (lo sustituyeron o truncaron): se vuelve a leer desde el principio (data: log_file).',
    'telemetry.log_dir_missing': 'LOG_DIR no existe (montaje caído o ruta equivocada): no se agrega nada ni se poda ningún desplazamiento.',
    'telemetry.disabled': 'La tarea de telemetría se omitió porque TELEMETRY_ENABLED está apagado o falta WAREHOUSE_DATABASE_URI.',
    'warehouse.done': 'Una ejecución del ETL del almacén terminó (data: bookings, reminders, batches, days_rebuilt, reconciled_deleted, periods_frozen, backfill, duration_ms).',
    'warehouse.failed': 'El ETL del almacén falló, con traceback; la siguiente ejecución continúa desde la última marca confirmada.',
    'warehouse.disabled': 'La tarea del ETL se omitió porque WAREHOUSE_ENABLED está apagado.',

    # API de estadísticas (nunca nombres de cliente en estos eventos)
    'stats.served': 'Una consulta de estadísticas servida (data: kind=dashboard|query|catalog, sections o group_by, cache=HIT|MISS|BYPASS, duration_ms).',
    'stats.unavailable': 'El almacén no respondió a una consulta de estadísticas (con traceback); la API contesta 503 sin tocar la BD operacional.',

    # El propio sistema de logs
    'log.dropped': 'La cola de logs se llenó y se descartaron líneas (data: dropped).',
    'app.exception': 'Excepción capturada y tratada en el código, con su traceback (error.stack).',
    'app.message': 'Mensaje sin evento propio (por defecto).',
}
