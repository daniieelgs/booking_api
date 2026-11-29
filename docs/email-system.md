# Sistema de email

- Los envía la tarea de Celery `send_mail_task` (cola `priority`, `max_retries=MAX_RETRIES_SEND_EMAIL`=12, espera entre reintentos `60 * RETRY_SEND_EMAIL` segundos = 2 h por defecto, es decir, 24 h de margen) en `celery_app/tasks.py`; el renderizado y el envío están en `helpers/EmailController.py`. `check_booking_status` y `daily_worker` (backup a las `DAILY_HOUR:DAILY_MINUTE`, por defecto 03:00) corren en la cola `default`; beat solo programa `daily_worker`.
- **Garantías de entrega** (medidas con Redis real y un worker prefork en `tests/integration/services/test_zz_email_redelivery.py`):
  - `task_acks_late=True`: si un worker muere a mitad de un envío, el email no se pierde (Redis lo reentrega).
  - `CELERY_VISIBILITY_TIMEOUT`=1800 s: la tarea de un worker muerto se recupera pasados unos 30 min (mantenlo por encima de `EMAIL_CLAIM_TTL`=300 s).
  - Un reintento espera 2 h, más que el visibility timeout, así que Redis reentrega copias de él; por eso `send_mail_task` es idempotente por id de tarea (`email_sent:<id>` tras un envío correcto, un claim atómico corto mientras envía y `email_attempt_done:<id>:<retries>` para que solo una copia programe el siguiente reintento: un email y una cadena de reintentos).
  - Una petición nueva para la misma reserva y tipo es otra tarea y envía su propio email.
  - Los errores de Redis nunca bloquean un email (fallo abierto: un posible duplicado es mejor que un email perdido).
- **Plantillas**: son ficheros HTML por local guardados como ficheros públicos: `public/<local_id>/pages/email_{confirmation,confirmed,cancelled,updated,reminder}.html`, subidos con `POST /api/v1/files/pages` (servidos en `/public/pages/local/<local_id>/<nombre>`). El `<title>` es el asunto del email; los marcadores `KEYWORDS_PAGES` de `globals.py` se sustituyen en `render_page`. **`public/` está en `.gitignore`**: las plantillas solo existen en el disco de cada servidor.
- **Proveedores**: filas `local.local_settings.smtp_settings`, probadas por orden de `priority` por `mail_local_sender`. Cada fila tiene límites diarios/mensuales, contadores y fechas de reinicio; cuando un proveedor alcanza su límite o falla, se usa el siguiente. Las contraseñas se guardan cifradas (`helpers/security.py` `decrypt_str`, clave `CRYPTO_KEY`). El local de producción tiene tres proveedores para que sus planes gratuitos sumados cubran el mes.
- **Requisito innegociable**: toda reserva debe acabar con su email, incluso con caídas de SMTP o reinicios. Mantén la cola duradera (Redis AOF) y no descartes tareas en silencio. Carencia conocida (registrada en el backlog): un email que falla durante más de 24 h se pierde; no hay un job de reconciliación.

## Plantillas: subir y bloques opcionales

Hay una **plantilla de ejemplo** neutra del recordatorio en [`templates/email_reminder.example.html`](templates/email_reminder.example.html) (sin marca ni datos reales; el diseño real de cada local vive solo en su servidor, nunca en el repo público). Cópiala, ponle tu diseño y súbela como página del local.

**Subir (o reemplazar) una plantilla.** Con un token `refresh` de un worker del local (`POST /api/v1/local/login`), campo `file` del formulario y el nombre del fichero como nombre de la página; subir otra vez el mismo nombre la **reemplaza**:

```
curl -X POST "https://<api>/api/v1/files/pages" -H "Authorization: Bearer <token refresh del local>" -F "file=@email_reminder.html"
```

**Hay que subirla en cada servidor** (primario y secundario): los ficheros están en el disco de cada uno (`public/` no se versiona ni se replica), aunque la fila de la tabla `file` sea compartida. Comprueba cada servidor con `GET /public/pages/local/<local_id>/email_reminder.html`.

**Marcadores.** Los de `KEYWORDS_PAGES` (`globals.py`): datos de la reserva y del local (`{client_name}`, `{date}`, `{time}`, `{service}`, `{worker}`, `{cost}`, `{address}`, `{address_maps}`...) y los enlaces `{confirmation_link}`, `{cancel_link}`, `{update_link}` y `{unsubscribe_link}`, que ya llevan el token de la reserva. Cada uno sale de su ajuste: `local_settings.confirmation_link|cancel_link|update_link` y, para la baja del recordatorio, `local_reminder_settings.unsubscribe_link`. **Cada enlace se construye con su propio ajuste** (el de cambiar nunca se deriva del de cancelar; test de regresión en `tests/unit/test_email_controller.py` y `tests/unit/test_reminder_email_render.py`).

**Bloques opcionales.** Lo que va entre `<!-- UPDATE:START -->` y `<!-- UPDATE:END -->` se elimina entero del correo si el local no tiene `update_link`, y lo que va entre `<!-- UNSUBSCRIBE:START -->` y `<!-- UNSUBSCRIBE:END -->`, si no tiene enlace de baja: así nunca sale un botón con `href=""`. Cada marca debe aparecer **una sola vez** y no se puede escribir su texto literal dentro de un comentario (el primer `-->` lo cierra). **Qué botones lleva un correo lo decide la plantilla**, no un ajuste: quita el bloque `UPDATE` si no quieres el botón de cambiar (hoy, desactivado para Sublime).

**Avisos.** Si la plantilla tiene un enlace **visible** (fuera de comentarios HTML) cuyo ajuste está vacío, el correo se envía igualmente pero el log registra `The page '<pagina>' shows {marcador} but the setting '<ajuste>' is empty` (un aviso por correo y enlace). Los marcadores dentro de comentarios (botones desactivados) o de un bloque opcional ya eliminado no avisan. Un `{cancel_link}` visible con `local_settings.cancel_link` vacío es un fallo de configuración: el botón de cancelar del recordatorio saldría sin destino.

