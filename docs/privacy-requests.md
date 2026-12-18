# Derechos de acceso y supresión (#223, #224)

Un cliente puede pedir desde el frontend **el informe de sus datos** (acceso, art. 15 RGPD; #223) y **que se borren** (supresión, art. 17; #224). El
administrador puede hacer lo mismo por otra vía. Plazo legal: un mes; el flujo automático responde en minutos.

## Principio

Los datos solo se entregan (o se borran) **por el mismo canal que se indicó**, y **solo los que coinciden con ese identificador**. Controlar el correo es la prueba de
identidad. Las identidades no se unen sin prueba: otro correo es otra solicitud, y un teléfono compartido (#172) no arrastra los datos de quien lo comparte (si una
ficha `client` tiene reservas de dos personas, no se entrega ni se borra en la solicitud de ninguna).

## Flujo público (apagado hasta `PRIVACY_PUBLIC_ENABLED=1`)

1. El frontend envía `POST /api/v1/privacy/access-request` `{local_id, email, website}` (`website` es un campo trampa oculto: debe ir vacío).
2. La respuesta es **siempre `202` con el mismo cuerpo**, haya o no datos. La búsqueda y el correo los hace una tarea de Celery (`send_privacy_link`, cola `default`), así
   que ni el contenido ni el tiempo de respuesta revelan quién es cliente. Un local desconocido tampoco se distingue.
3. Si hay datos (reservas o una baja de recordatorios de ese correo en ese local) se crea un token de 256 bits, se guarda **solo su hash** y se envía el enlace
   `<privacy_access_url del local>#kind=access&token=...` (en la supresión, `privacy_erasure_url`) al mismo correo. El token va en el fragmento (`#`): no llega a los registros del servidor del frontend ni al `Referer`.
4. La página del frontend llama a `POST /privacy/link-status` `{token}` (no consume el enlace) y muestra «Descargar». Abrir el enlace, o un escáner antivirus del correo, no
   lo gasta.
5. `POST /privacy/access-request/confirm` `{token}` lo consume (de forma atómica: de dos peticiones simultáneas solo una gana) y devuelve el ZIP. Si la generación falla,
   el enlace se devuelve a su estado para reintentar. Caduca a las `PRIVACY_LINK_TTL_HOURS` (72 por defecto).

**Identidad = igualdad exacta.** La BD solo preselecciona; después se compara en Python con `fold_email` (quita espacios y pasa a minúsculas **solo las letras ASCII**), porque la
colación de MariaDB suele ignorar acentos (`gmaíl.com` = `gmail.com`) y `str.lower()` convierte el signo Kelvin en una `k`: con eso un atacante podría pedir los datos de otra
persona y recibir el enlace en su propia dirección. El enlace se envía a la dirección **verificada**, no al texto recibido.

Límites (Redis, **falla cerrado**: si Redis no responde se rechaza, porque sin límite sería un cañón de correo contra un tercero):
- Por IP: `PRIVACY_RATE_IP_PER_HOUR` (10); `429` con `Retry-After`. Las IPv6 se agrupan por /64. Hay que comprobar `TRUSTED_PROXIES` (`docs/infrastructure.md`): con 0 detrás de
  un proxy todos comparten una IP; con más saltos de los reales el `X-Forwarded-For` es falsificable.
- Por correo: **nunca un 429** (lo podría provocar un tercero para impedir que el titular ejerza su derecho, y delataría el correo). Un enfriamiento de 10 minutos
  (`LINK_COOLDOWN_MINUTES`, también frena los reintentos de la tarea) y un tope de `PRIVACY_RATE_ID_PER_DAY` (3) enlaces enviados al día; pasado el tope no se envía nada y la
  respuesta sigue siendo la misma `202`. Los enlaces ya enviados siguen valiendo 72 h, así que el titular siempre tiene uno vivo.
Esto no sustituye a #204 (límites del resto de endpoints públicos).

Hoy **solo por correo**: el enlace llega siempre a un correo, y el correo es la única identidad. El teléfono como identidad (WhatsApp) espera a #132. Mientras tanto, el formulario de acceso admite un
**teléfono opcional** que solo sirve de ayuda (no identifica a nadie):

- **Se tiene en cuenta únicamente si** es un móvil utilizable, **no** está en la lista de teléfonos excluidos del local (números de prueba, de relleno o del propio salón, compartidos por muchas
  personas) y consta en una reserva de **ese correo** que ya **pasó y está en estado Hecha** (`D`; cualquier otro estado, incluida una Confirmada ya pasada, no vale). Si no se cumple algo, se ignora **sin avisar**
  y el correo, la respuesta `202` y el informe son como si no se hubiera escrito. Sin esa última condición cualquiera podría escribir el teléfono de otra persona con un correo suyo; con ella tiene que haber
  ocupado antes un hueco real con él. **Es un freno, no una verificación**: lo cierra de verdad la verificación del teléfono por WhatsApp (#132).
- **Qué cambia en el informe:** (1) con teléfono verificado de ese modo, ese teléfono sale completo y los demás, ocultos a medias; (2) se añade `otros_correos_con_tu_telefono`: una fila por cada **otro correo**
  que figura en reservas del local con ese teléfono (ficha de cliente o reserva), con el teléfono y el correo oculto a medias, **y nada más** (ni nombre, ni fechas, ni servicios, ni cuántas reservas). Para
  ver esos datos hay que pedir el informe con ese otro correo.
- **Ocultación (`helpers/PrivacyMask.py`):** correo = primer y último carácter de lo anterior a la `@` y el dominio entero (`m*****a@example.com`); con 3 caracteres o menos solo el primero, porque si no se vería casi
  toda la dirección. Teléfono = primer dígito y dos últimos (`6*****22`). El **número de asteriscos es fijo** (5): no se revela la longitud. En el informe **público** todos los teléfonos salen ocultos
  (también los de la ficha de cliente, de `blocked_phone` y de la lista de excluidos) salvo el verificado; el informe del **administrador** va completo, porque ya identificó a la persona por otra vía.
- **No influye en la supresión** (#224): `POST /privacy/erasure-request` con `phone` da `422`; borrar por un teléfono sin verificar permitiría borrar reservas ajenas.
- **Dónde se guarda:** viaja en los argumentos de la tarea y, **ya validado**, cifrado en `privacy_request.phone_enc` con el mismo ciclo de vida que `identifier_enc` (NULL al consumirse, fallar o caducar).
  El registro permanente solo guarda el HMAC del correo. Las comprobaciones se **repiten al generar el informe**.

Antes de abrir el canal de teléfono hay que aplicar al teléfono la misma regla de «ficha compartida
entre dos personas» que ya rige para el correo (hoy el endpoint de administrador por teléfono entrega todas las reservas de esa ficha, incluidas las de quien comparte el número, #172).

## Supresión (#224)

`POST /privacy/erasure-request` (mismo formulario, mismas garantías de respuesta idéntica y de límites que el acceso) envía un enlace de un solo uso al correo. **Pedir no borra nada**: la
página del frontend (la `privacy_erasure_url` del local, a la que apunta `...#kind=erasure&token=...`) debe explicar qué se borra y qué no, y solo `POST /privacy/erasure-request/confirm` `{token}` ejecuta el borrado.
Alguien que conozca el correo de otra persona puede **pedir** la supresión, pero no ejecutarla: el enlace llega a la bandeja de su titular. Un enlace de acceso no sirve para borrar ni al revés.

Qué hace (`helpers/Erasure.py`; qué tablas lo dicta `helpers/ClientDataMap.py`, columna `erase`, y un test comprueba que coinciden):
1. **Reservas futuras:** se cancelan y se envía el correo de cancelación de siempre, **antes** de borrarlas (un fallo de SMTP se registra y no frena la supresión).
2. Se intenta copiar al almacén lo que falte (hechos sin datos personales) para no perder las estadísticas de esas reservas, en **una sola pasada** del ETL (esto corre dentro de la petición; lo
   que falte lo copia el ETL del beat). Sin `PRIVACY_HMAC_KEY` **no se empieza** (503, sin cancelar ni borrar nada): las bajas no se podrían seudonimizar.
3. En una transacción: borra las reservas de esa persona en ese local (y `service_booking`, `reminder`, `reminder_consent`, `booking_staff_creation`) y su ficha `client` **si no la comparte
   con otra persona** (y sus inscripciones). Los **teléfonos excluidos** (`local_reminder_excluded_phone`) solo se quitan al suprimir **por teléfono**: por correo no se tocan, son un ajuste del salón.
4. **Bajas de recordatorios:** no se borran, se **seudonimizan** (`hmac:<64 hex>` en `blocked_email.email_norm` / `blocked_phone.phone_norm`): se sigue respetando que no quiere recibir
   correos sin guardar el correo. La base legal es cumplir su oposición. Las rutas de envío (`helpers/ReminderConsentController.py`) comprueban el valor en claro y el seudonimizado. **`PRIVACY_HMAC_KEY` debe estar
   también en el worker y el beat de recordatorios**: sin ella no se puede comprobar una baja seudonimizada y, por seguridad, no se envía ningún recordatorio a ese local (error `privacy.blocklist_unverifiable`).
5. En el almacén los hechos se quedan (no tienen nombre, correo ni teléfono) y se marcan `source_deleted` **antes** de borrar, para que la reconciliación no los convierta en cancelados; su `client_ref`
   queda como un número sin nadie detrás (decisión del 07/12).

Si el proceso muere a mitad (tiempo máximo del servidor, falta de memoria) tras consumir el enlace, no se libera solo: la persona pide otro enlace (pasados 10 minutos) o el administrador repite la
operación, que es idempotente. **Cambiar `PRIVACY_HMAC_KEY` deja de reconocer las bajas ya seudonimizadas** (sin error: se volvería a escribir a quien se dio de baja): no se cambia sin reseudonimizarlas.

Los logs (90 días) y las copias (35 días) caducan solos: la respuesta al titular debe decirlo (`docs/retention.md`, `docs/db-backups.md`: qué pasa al restaurar). Es **idempotente**: repetirlo devuelve `no_data`.

**Administrador:** `DELETE /api/v1/admin/privacy/client` `{local_id, email | phone, dry_run?, confirm?}`. Sin `confirm: true` ni `dry_run: true` da `422`; con `dry_run` solo cuenta. Haz una copia
reciente de la BD antes de usarlo en producción. Por teléfono se borra todo lo que tenga ese teléfono, también reservas con otro correo de quien lo comparta (#172), y se avisa a esos correos de la cancelación de sus reservas futuras. Por eso `dry_run` devuelve
`distinct_emails` y, si hay más de uno, borrar exige además `accept_shared: true` (`422` si no). También se seudonimizan las bajas de los correos de las reservas borradas que no conserven otra reserva.

## Qué contiene el ZIP

Se genera **en memoria al descargarlo**; no se escribe ningún fichero con datos personales en disco (un test lo vigila). `informe.txt` (qué datos, para qué, con qué base legal,
cuánto tiempo, derechos), `datos.json` y un CSV por tabla con filas. Las tablas y columnas salen de `helpers/ClientDataMap.py` (columnas `export`): al añadir una tabla con
datos de cliente hay que declararla allí y añadirle su resolutor en `helpers/Privacy.py` (`RESOLVERS`); un test lo exige. En el CSV, un valor que empieza por `=`, `+`, `-`
o `@` (nombre o comentario escrito por un tercero) se antepone con `'` para que una hoja de cálculo no lo ejecute.

## Endpoint de administrador

`POST /api/v1/admin/privacy/client/report` `{local_id, email | phone}` (token de administrador) devuelve el mismo informe para atender solicitudes que llegan por otra vía
(por teléfono o en persona, por ejemplo). Por teléfono se entrega todo lo que hay de ese teléfono, incluida la ficha `client`. Deja una fila en `privacy_request` con el id del token
del administrador. El identificador va en el **cuerpo**, no en la URL, para que no quede en los registros de acceso.

## Registro: `privacy_request`

Una fila por solicitud (también las que no tenían datos y las del administrador): tipo, local, canal, estado (`sent`, `no_data`, `completed`, `failed`, `expired`), fechas y
`identifier_hmac` (HMAC-SHA256 con `PRIVACY_HMAC_KEY`). **Nunca guarda el correo ni el teléfono en claro.** Mientras el enlace está vivo, el identificador va además
**cifrado** (Fernet, `CRYPTO_KEY`) en `identifier_enc` (y, en el acceso, el teléfono opcional ya validado en `phone_enc`), porque al confirmar hay que saber de quién son los datos; se pone a NULL al consumirse, fallar o caducar (la purga
diaria, paso `tokens`, limpia los caducados y los marca `expired`). El correo viaja en los argumentos de la tarea de Celery hasta que se ejecuta (el broker es privado; Celery no guarda
resultados) y los logs no lo llevan (solo ids y resultado, `docs/logging.md`; las señales de Celery registran el nombre de la tarea, no sus argumentos). Cambiar `PRIVACY_HMAC_KEY` no rompe nada, pero el HMAC de las solicitudes anteriores deja de coincidir.

## Activar (por orden)

1. Aplicar `docs/migrations/privacy-M1-requests.sql`, `privacy-M2-blocklist-pseudonym.sql` y `privacy-M3-page-urls.sql` **antes** del código (BD compartida; son aditivas).
2. Definir `PRIVACY_HMAC_KEY` (aleatoria y larga; **la misma en todos los procesos**: API, `worker`, `reminder-worker` y `reminder-beat`) ; reiniciar `web`, `worker` y los de recordatorios.
3. Probar primero el endpoint de administrador con un cliente de prueba y, en el secundario o en staging (`docs/staging.md`), el flujo completo con un correo permitido.
3b. **Páginas de cada local (#297):** la web de cada local tiene sus propias páginas, así que no hay una URL global. Se guardan en `local_settings` (`privacy_access_url`: descargar los datos; `privacy_erasure_url`: eliminarlos; `https`, sin `#`) con `PUT`/`PATCH /local` (bloque `local_settings`) o con SQL. Si una web usa una sola página, la misma URL en las dos. **Un local sin URL no envía nada** (la respuesta pública sigue siendo el mismo `202`; queda `privacy.not_configured` en los logs con su `local_id`).
3c. **Diseño de los correos (opcional, por local):** cada local puede subir como página (`POST /files/pages`, en **cada servidor**, como `email_confirmed.html`; ver `docs/email-system.md`) `email_privacy_access.html` y `email_privacy_erasure.html`. Marcadores: `{local_name}`, `{link}` (obligatorio: sin él se ignora la página y sale el correo mínimo), `{ttl_hours}` y `{contact_email}` (`local_settings.email_contact`, o el correo del local); el asunto es el `<title>`. Los valores salen escapados. Sin página, se envía el correo mínimo por defecto (`render_email`). El diseño de cada local vive solo en su servidor, no en el repo.
4. Cuando el frontend tenga el formulario y la página de descarga: `PRIVACY_PUBLIC_ENABLED=1` y reiniciar. Apagarlo: ponerlo a `0` y reiniciar.

## Pendiente de decidir

- **Cuánto se conserva `privacy_request`** (son datos seudónimos que prueban que se atendió el derecho). Propuesta: 3 años; aún sin purga.
- Entrega por WhatsApp del enlace (#132).
