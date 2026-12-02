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

**Fecha en palabras (#191).** Además de `{date}` (`28/07/2025`) hay dos marcadores en español, que valen para cualquier plantilla: `{date_long}` (`lunes, 28 de julio`) y `{day_relative}` (`hoy`, `mañana` o `el lunes`). `{day_relative}` se calcula en el momento del envío con el reloj de la zona del local; cualquier día que no sea hoy ni mañana, también una cita ya pasada, sale con su día de la semana. Úsalo en vez de escribir «mañana» a mano, que es falso en una reserva de última hora o en un envío adelantado por la franja de silencio: p. ej. título «Nos vemos {day_relative}» y subtítulo «{date_long} · {time}». Los nombres de día y mes están fijos en el código (no dependen del idioma del contenedor). **Una plantilla con marcadores nuevos solo debe subirse a un servidor que ya ejecute el código que los reemplaza**; si no, el cliente vería el texto `{date_long}` literal.

**Bloques opcionales.** Lo que va entre `<!-- UPDATE:START -->` y `<!-- UPDATE:END -->` se elimina entero del correo si el local no tiene `update_link`, y lo que va entre `<!-- UNSUBSCRIBE:START -->` y `<!-- UNSUBSCRIBE:END -->`, si no tiene enlace de baja: así nunca sale un botón con `href=""`. Cada marca debe aparecer **una sola vez** y no se puede escribir su texto literal dentro de un comentario (el primer `-->` lo cierra). **Qué botones lleva un correo lo decide la plantilla**, no un ajuste: quita el bloque `UPDATE` si no quieres el botón de cambiar (hoy, desactivado para Sublime).

**Vista previa (enviarte una prueba).** `scripts/send_reminder_preview.py` renderiza una plantilla con los datos de una reserva existente y la envía **solo** a la dirección que le pases (nunca al cliente de la reserva), por el SMTP del local. No crea recordatorios, no pasa por el barrido y no toca la reserva. Se ejecuta dentro del contenedor web de cada servidor, desde la raíz del repo:

```
docker exec -i -w /app <contenedor web> python scripts/send_reminder_preview.py --booking <id> --to tu@correo
```

- `--template ruta.html` prueba un fichero local (hay que tenerlo dentro del contenedor, p. ej. con `docker cp`) en lugar de la plantilla desplegada: así se ve antes de subirla. Sin él se usa la del servidor donde se ejecuta, que puede no ser la misma que la del otro.
- `--page` elige otro correo (`confirmation`, `confirmed`, `cancelled`, `updated`; por defecto `reminder`). `--dry-run` renderiza sin enviar ni gastar cuota; `--save-html fichero` guarda el HTML para abrirlo en el navegador.
- Por defecto los botones llevan un token de relleno (no funcionan) y no se escribe en la BD, salvo el contador de cuota que implica todo envío. Con `--real-links` se genera un token de la reserva (queda en `session_token`) para probar de verdad cancelar y la baja.
- Al terminar imprime un resumen: la reserva (con el correo del cliente enmascarado), el destino, la plantilla usada, el proveedor SMTP que envió y una barra con la cuota de día y de mes de cada proveedor del local. **Cada prueba gasta cuota real.**

**Avisos.** Si la plantilla tiene un enlace **visible** (fuera de comentarios HTML) cuyo ajuste está vacío, el correo se envía igualmente pero el log registra `The page '<pagina>' shows {marcador} but the setting '<ajuste>' is empty` (un aviso por correo y enlace). Los marcadores dentro de comentarios (botones desactivados) o de un bloque opcional ya eliminado no avisan. Un `{cancel_link}` visible con `local_settings.cancel_link` vacío es un fallo de configuración: el botón de cancelar del recordatorio saldría sin destino.

## Recordatorio de cita (tipo `REMINDER_EMAIL`)

Es un correo más (misma rotación de proveedores SMTP y mismas cuotas por local que los demás, **sin presupuesto aparte**), pero con garantías distintas a las de los emails de reserva, porque aquí lo peor no es perder un recordatorio sino enviar dos:

- **Cola y worker propios.** Va por la cola `reminders` y la consume el `reminder-worker` (ver [`infrastructure.md`](infrastructure.md#recordatorios-de-reserva-contenedores-aislados)); una ráfaga de recordatorios no retrasa a los emails de reserva (`priority`). El requisito innegociable de arriba (toda reserva acaba con su email) sigue gobernado por el `worker` de siempre.
- **A lo sumo uno por reserva y hora de cita.** La BD manda: una fila `reminder` por `(reserva, hora de cita)` (`UNIQUE`) y un *claim* atómico antes de enviar (`pending` → `sending`), así que una tarea entregada dos veces, dos barridos o los dos servidores a la vez envían **un** correo. Un cambio de hora de la cita es otro recordatorio.
- **Revalidación justo antes de enviar.** Reserva confirmada y a la misma hora, email válido, consentimiento vigente, email no bloqueado y más de `min_minutes` de antelación; si no, la fila pasa a su estado terminal y no sale nada.
- **Reintentos lineales, sin Celery.** Si el envío falla, la fila vuelve a `pending` con espera `REMINDER_RETRY_MINUTES` × nº de intento y el barrido la reencola; tras `REMINDER_MAX_ATTEMPTS` queda `abandoned` (no se reenvía). La tarea no usa reintentos de Celery (`max_retries=0`).
- **Riesgo conocido y aceptado.** Si el worker muere **justo** después de que el proveedor SMTP acepte el mensaje y antes de marcar `sent`, el rescate del claim (a los `REMINDER_CLAIM_TTL` segundos) reintentará y puede duplicarlo. Es el precio de no perder nunca un recordatorio; el barrido lo avisa (`Reminder alert [recovered]`).
- **Plantilla** `email_reminder.html` por local (ver la sección anterior), con enlace de baja opcional (`local_reminder_settings.unsubscribe_link`) y botón de cancelar con el token de la reserva.
- **Avisos.** Proveedores caídos o sin cuota, recordatorios abandonados, claims atascados y cola retrasada dejan líneas `Reminder alert [...]` en el log; el detalle y qué hacer en cada caso, en [`reminders.md`](reminders.md#avisos-automáticos-log-y-comprobaciones-desde-fuera).

