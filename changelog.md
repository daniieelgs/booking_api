
# Endpoint changelog

- **Precio por reserva** (#340; v1.12.0; sin cambios de contrato, el frontend no necesita cambios):
    1. `services[].price` y `total_price` de una reserva son los del momento de reservar: cambiar el precio de un servicio ya no cambia las reservas creadas. Vale para todas las respuestas con reservas (`/booking`, sus listados, `GET /client/{id}`), los emails, el informe de privacidad y las estadísticas.
    2. Cambiar fecha, hora o peluquero conserva el precio; un servicio añadido al modificar la reserva entra al precio vigente.
    3. Los endpoints de `/service` y `/work_group` siguen devolviendo el precio vigente del catálogo.
    4. Requiere `docs/migrations/prices-M1-service-booking-price.sql` y `prices-M2-backfill.sql` antes de desplegar; después, una vez, `scripts/fix_frozen_prices.py` corrige el almacén.

- **Desactivar servicios** (v1.11.0; **el backoffice necesita cambios para usarlo**) :
    1. Los servicios ganan el campo **`active`** (`true` por defecto). Se cambia con `PUT /service/{id}` enviando el servicio completo más `"active": false` o `true`; si se omite, no cambia.
    2. Un servicio inactivo no sale en `GET /service/local/{local_id}`, `GET /work_group/local/{local_id}/services`, `GET /work_group/{id}/services` ni en los grupos de los endpoints de peluqueros. La web no necesita cambios.
    3. **El backoffice debe listar con `include_inactive=true`** (en los tres primeros) para ver los inactivos y poder reactivarlos o eliminarlos. En `/service/local` y `/work_group/local/.../services` incluye también los grupos inactivos.
    4. Reservar un servicio inactivo devuelve `404`, igual que uno que no existe. El personal tampoco puede; la dueña solo con `force=true`. Las reservas que ya lo tenían lo conservan y se pueden modificar.
    5. `DELETE /service/{id}` sigue respondiendo `409` mientras tenga reservas pendientes o confirmadas sin terminar. **Arreglado:** borrar un servicio usado por reservas ya terminadas respondía `500`; ahora lo elimina y esas reservas dejan de mostrarlo (y de sumar su precio). Sigue respondiendo `409` si alguna reserva antigua sin peluquero solo tiene ese servicio (se perdería de qué local es): se deja desactivado. `DELETE /service` (todos) responde `409` con reservas pendientes o confirmadas.
    6. Requiere `docs/migrations/service-M1-active.sql` antes de desplegar.

- **Protección ante ráfagas de peticiones** (#322; v1.10.0; ver `docs/rate-limits.md`) :
    1. Cualquier petición con cuerpo de más de **16 MB** recibe `413`; sin un token válido, el tope es de **128 KB** (`413`; `411` si llega sin `Content-Length`).
    2. Con el servidor saturado, el primario responde `503` o `504` con `Retry-After` y cabeceras CORS. Conviene tratarlos como el `429`: avisar y reintentar.
    3. Con `RATE_LIMIT_FLOOD_MODE=enforce` (apagado por defecto), más de 300 peticiones en 10 s desde una IP reciben `429` con `Retry-After`.
    4. El margen extra de `RATE_LIMIT_AUTH_FACTOR` exige un token con firma válida; antes bastaba la cabecera `Authorization`.
    5. `GET /health` puede devolver un estado de hasta 3 s de antigüedad.

- **Sincronización de ficheros públicos entre servidores** (v1.10.0) :
    1. Basta con subir un logo, una imagen o una página en un servidor: el otro lo descarga al pedirlo y una tarea diaria actualiza los cambiados y retira los borrados. Apagada hasta `FILE_SYNC_ENABLED=1`. Ver `docs/file-sync.md`.
    2. `POST /api/v1/admin/files/sync` (`dry_run`): sincronización manual del servidor llamado, con token de administrador.
    3. `POST /api/v1/files/logos` y `/gallery` con un fichero ya registrado devuelven `409` sin escribir en disco (antes podían responder `500`); `DELETE` funciona aunque ese servidor no tenga el fichero.
    4. `GET /public/...` de un fichero registrado que no se pudo descargar de su origen devuelve `500`.
    5. Requiere `docs/migrations/files-M1-sync.sql` antes de desplegar.

- **Todas las respuestas** (v1.9.5) :
    1. Errores `401` de JWT: el `message` pasa a ser fijo y ya no detalla el motivo. Con `error: "invalid_token"` es siempre `The token is invalid.`; con `error: "token_unauthorized"`, `Missing Authorization Header`. Los códigos de estado y el campo `error` no cambian: los frontends deben basarse en ellos, no en el texto.
    2. Nuevas cabeceras `X-Content-Type-Options: nosniff` y `X-Frame-Options: DENY`, y `Content-Security-Policy` en las respuestas JSON. No afectan a `fetch`/XHR. `/public` (imágenes y páginas) y CORS quedan igual.

- **Reservas desde el backoffice** (v1.9.4) :
    1. `POST /booking/local/{id}`: el tope `BOOKING_MAX_ACTIVE_PER_CONTACT` cuenta solo las reservas hechas en la web. Las creadas por el personal o el administrador ya no gastan el cupo del cliente.
    2. `POST /booking` (personal): **cambio de comportamiento** para el peluquero. Antes su `worker_id` se sustituía siempre por el suyo; ahora puede reservar para cualquier peluquero del local, y **sin `worker_id` se asigna uno libre** (ya no él mismo). El panel debe enviar `worker_id` si quiere que sea para quien reserva. `force` sigue siendo solo de la dueña. El peluquero sigue sin poder ver ni cancelar reservas de otros.
    3. `POST /booking` (personal) admite el campo opcional `reminder_opt_in` (recordatorio del día antes), igual que la reserva web. Enviarlo solo si el cliente lo ha pedido o rechazado.

- **Todas las respuestas JSON** (#308; v1.9.4; sin cambios de contrato): van comprimidas con gzip (`Content-Encoding: gzip`, `Vary: Accept-Encoding`) cuando el cliente manda `Accept-Encoding: gzip`. El frontend no cambia: el navegador y `fetch` descomprimen solos. Ver `docs/infrastructure.md`.

- **GET api/v1/booking/all | /all/week | /all/month y las vistas públicas de reservas** (#305; v1.9.3; sin cambios de contrato): el listado cargaba los servicios de cada reserva con una consulta propia (N+1) y un mes con ~470 reservas hacía ~950 consultas y tardaba ~9 s. Ahora los carga todos en una consulta y el número de consultas no depende de cuántas reservas haya. La respuesta es idéntica (`services`, `total_price`).

- **PUT | PATCH | GET api/v1/local** (bloque `local_settings`) y solicitudes de privacidad (#297; v1.9.2; migración `privacy-M3-page-urls.sql`) :
    1. `local_settings` gana **`privacy_access_url`** (página de la web del local para descargar los datos) y **`privacy_erasure_url`** (página para confirmar la eliminación), como `cancel_link`/`update_link`. Se envían en `PUT`/`PATCH /local` dentro de `local_settings`; deben ser `https` y **sin `#`** (el backend añade `#kind=...&token=...`), o `null` para quitarlas (`422` si no). Si la web usa una sola página, la misma URL en las dos.
    2. Sustituye a la variable global `PRIVACY_PAGE_URL` (eliminada). Un local **sin sus URL no envía enlaces**: `POST /privacy/access-request` y `/erasure-request` siguen respondiendo el mismo `202` (no se revela qué locales están configurados), pero no sale ningún correo y queda `privacy.not_configured` en los logs con su `local_id`. Hay que configurarlas **antes** de activar `PRIVACY_PUBLIC_ENABLED`.
    3. Los correos de privacidad pueden llevar el diseño del local: páginas `email_privacy_access.html` y `email_privacy_erasure.html` subidas con `POST /files/pages` (marcadores `{local_name}`, `{link}` obligatorio, `{ttl_hours}`, `{contact_email}`; asunto = `<title>`). Sin ellas, correo mínimo por defecto.

- **POST | api/v1/local/login** y permisos del peluquero (#295; v1.9.1; **cambio visible para la gestión**) :
    1. `POST /local/login` devuelve además **`role`** (`"L"` dueña del local, `"W"` peluquero) y **`worker_id`** (id del peluquero; `null` para la dueña). La gestión debe usarlos en vez de comparar correos. `POST /local/refresh` no los devuelve (solo lo usa la dueña).
    2. **El peluquero (`W`) recibe `403`** (`You are not allowed to do this.`) al gestionar el salón: `POST`/`PUT`/`DELETE` de `/service`, `/worker`, `/work_group` y `/timetable`; `PUT`/`PATCH /local`; y subir o borrar imágenes y páginas (`/files/...`). Antes podía hacerlo (solo se comprobaba que el recurso fuese de su local). Incluye editar sus propios datos con `PUT /worker/{id}`: lo hace la dueña.
    3. **Siguen abiertos al peluquero** los `GET` que pinta la agenda (servicios, peluqueros, grupos, horario), sus reservas y la lectura de días cerrados. Sin token: `401`, como siempre.
    4. Es el mismo `403` que ya daban reservas, días cerrados y estadísticas: el frontend no debe tratar un `403` como sesión caducada (eso es el `401`).

- **Límites de peticiones y protección anti-abuso** (#204; v1.9.0; todo apagado por defecto, ver `docs/rate-limits.md`) :
    1. **Nuevo `429 Too Many Requests` con cabecera `Retry-After` (segundos)** en cualquier endpoint, solo si el servidor tiene `RATE_LIMIT_MODE=enforce`: límite por IP en lecturas (240/min), escrituras (30/min) y en `POST /booking/local/{id}` (20/h). **Los dos frontends deben tratarlo** (avisar y reintentar tras `Retry-After`) antes de que se active; `Retry-After` va en `expose_headers` de CORS.
    2. `POST /booking/local/{id}` puede responder **`409`** («There are too many active bookings for this phone or email...») si el teléfono o el correo ya tienen `BOOKING_MAX_ACTIVE_PER_CONTACT` reservas pendientes o confirmadas sin terminar (0 = apagado).
    3. `GET /booking/local/{id}`, `/week` y `/month`: rango máximo de **62 días** (`422` si se supera); `days` de `/week` debe ser un entero de 1 a 31 (`400`/`422` si no; antes, indicarlo daba un `500`). Los listados del personal (`/booking/all...`) no tienen tope de rango, y `days` ahora funciona también en ellos.
    4. `/stats/*`: `429` si un mismo local pasa de 120 consultas por minuto (siempre activo).

- **PATCH | api/v1/booking/{booking_id}** (#278; v1.8.2): con un id que no existe devuelve `404` (antes `500`), como `PUT`.

- **Endpoints de reservas del backoffice** (endurecimiento, #270; v1.8.1; sin cambios de contrato en el uso normal) :
    1. `GET`, `PUT`, `PATCH`, `DELETE` de `/booking/{id}`, `GET /booking/confirm/{id}`, `DELETE /booking/cancel/{id}` y `GET /booking/all`, `/all/week`, `/all/month` devuelven **`403`** con una sesión que no sea de personal (p. ej. el token de un cliente del enlace del email, o uno de admin). Antes, `confirm` y `cancel` respondían `500`. Los frontends no los usan con esos tokens.
    2. `DELETE /booking/absent/{id}` de una cita futura (solo posible tras un `force` de la dueña): la comprobación del hueco y el cambio de estado van dentro del lock de reservas del local. Nueva respuesta `503` (local saturado, reintentar) además de `409` (hueco ocupado).
    3. `PUT` y `DELETE /booking/absent/{id}`: si otra petición cambió el estado de la reserva a la vez (p. ej. una cancelación), responde `409` y gana la primera.

- **POST | api/v1/client/search**, **GET | api/v1/client/{client_id}** y **GET | api/v1/booking/all** (buscador de clientes del backoffice, #267; v1.7.0) :
    1. Endpoints nuevos, solo para personal del local (sesión de la dueña `L` o de un peluquero `W`; otra sesión: `403`). Reglas, rendimiento y despliegue en `docs/client-search.md`.
    2. `POST /client/search` cuerpo `{q, limit?, cursor?}` (es un `POST` a propósito: el texto buscado son datos personales y así no queda en la URL, ni en los registros de acceso del servidor web ni en el historial del navegador): busca **sin rango de fechas** por nombre, correo o teléfono (`q` de 3 a 70 caracteres; `422` si no; los `%` y `_` son texto). Con `@`: principio del correo. Solo cifras: teléfono (empieza o termina por lo escrito, con o sin `34`). Otra cosa: nombre, donde cada palabra escrita debe ser el principio de una palabra del nombre (una sola palabra también busca en el principio del correo). Responde `200 {clients: [{client_id, name, email, phone, visits, last_booking: {id, datetime_init}|null, next_booking: {id, datetime_init}|null}], next_cursor, field}`, de la visita más reciente a la más antigua; `limit` 1–50 (20 por defecto); `next_cursor` es opaco y es `null` en la última página. `429` con `Retry-After` pasadas 120 búsquedas por minuto y sesión (`CLIENT_SEARCH_RATE_PER_MINUTE`). Las respuestas llevan `Cache-Control: no-store`. El frontend debe esperar a que se deje de teclear y cancelar la petición anterior.
    3. `GET /client/{client_id}?limit=20&cursor=...`: ficha del cliente: `200 {client: <el mismo resumen>, bookings: [{id, datetime_init, datetime_end, status, worker: {id, name, last_name}, services: [{id, name, price}], total_price}], next_cursor}`, la más reciente primero. `404` si el cliente no existe para este local (también para uno de otro local) o, para la dueña, si no tiene reservas; `403` si es un peluquero y el cliente no tiene reservas suyas.
    4. **Quién ve qué:** la dueña, todos los clientes del local; un peluquero, solo los clientes con reservas suyas y únicamente los datos (nombre, correo, teléfono, visitas, historial) que salen de **esas** reservas.
    5. **Cambio visible para el peluquero:** `GET /booking/all`, `/booking/all/week` y `/booking/all/month` ahora incluyen `client_email` y `client_tlf` en cada reserva **propia** del peluquero (antes no); nunca los de reservas de otro peluquero. `GET /booking/{id}` ya los devolvía. La dueña no cambia.
    6. **Migración previa recomendada:** `docs/migrations/search-M1-client-search-index.sql` (índice `ix_booking_worker_search`; aditivo). Sin ella el buscador funciona pero es más lento.

- **POST | api/v1/privacy/erasure-request**, **POST | api/v1/privacy/erasure-request/confirm** y **DELETE | api/v1/admin/privacy/client** (derecho de supresión, #224; v1.6.0) :
    1. Endpoints nuevos, con el mismo modelo que el derecho de acceso (#223, `docs/privacy-requests.md`). Los dos públicos siguen apagados (`404`) hasta `PRIVACY_PUBLIC_ENABLED=1`; el de administrador no depende de ese interruptor.
    2. `POST /privacy/erasure-request` `{local_id, email, website?}` (con `phone` da `422`: el teléfono opcional solo sirve para el acceso): igual que `access-request` (siempre `202` idéntico, solo por correo, límite por IP). Si hay datos, el correo lleva `<PRIVACY_PAGE_URL>#kind=erasure&token=<token>`. **No borra nada.** `POST /privacy/link-status` `{token}` devuelve `kind: "erasure"` sin consumir el enlace.
    3. La página del frontend debe **explicar qué se borra** y pedir confirmación; solo `POST /privacy/erasure-request/confirm` `{token}` ejecuta el borrado: `200 {status, bookings, cancelled_future, clients, blocklist_pseudonymized, excluded_phones}` (`status`: `erased` o `no_data`); `404` si el enlace no vale, caducó o ya se usó; `500` si falla (no se ha borrado nada y el enlace sigue vivo). Un enlace de acceso no sirve aquí ni al revés.
    4. Qué hace: borra las reservas de esa persona en ese local (las **futuras se cancelan y se avisa por correo** antes), su ficha de cliente (si no la comparte con otra persona), consentimientos, recordatorios e inscripciones; **su baja de recordatorios se conserva seudonimizada** (HMAC) y sigue bloqueando. Irreversible.
    5. `DELETE /admin/privacy/client` (token de administrador) cuerpo `{local_id, email | phone, dry_run?, confirm?, accept_shared?}`: sin `confirm: true` ni `dry_run: true` da `422`; con `dry_run: true` solo cuenta (`status: "dry_run"`, y `distinct_emails`); idempotente (`no_data`). Por teléfono, si las reservas son de más de un correo (teléfono compartido) exige además `accept_shared: true` (`422` si no). `503` si falta `PRIVACY_HMAC_KEY` (no se toca nada). `401`/`403` sin token de administrador.
    6. **Migración previa obligatoria:** `docs/migrations/privacy-M2-blocklist-pseudonym.sql` (ensancha `blocked_phone.phone_norm`) además de la de #223. **`PRIVACY_HMAC_KEY` debe estar también en el worker y en el beat de recordatorios**: sin ella, una baja seudonimizada no se puede comprobar y por seguridad no se envía ningún recordatorio a ese local (error `privacy.blocklist_unverifiable`).

- **POST | api/v1/privacy/access-request**, **POST | api/v1/privacy/access-request/confirm**, **POST | api/v1/privacy/link-status** y **POST | api/v1/admin/privacy/client/report** (derecho de acceso, #223; v1.5.0) :
    1. Endpoints nuevos. Los tres públicos están **apagados** (`404`) hasta que se active `PRIVACY_PUBLIC_ENABLED=1`; el de administrador no depende de ese interruptor. Flujo y contrato completos en `docs/privacy-requests.md`.
    2. `POST /privacy/access-request` (sin token): cuerpo `{local_id, email, website?}`. `website` es un campo trampa: el formulario debe enviarlo vacío (oculto). Responde **siempre `202`** con el mismo cuerpo `{message}` haya o no datos asociados al correo; si los hay, llega por correo un enlace de un solo uso. Siempre por correo. **`phone` es opcional** (móvil; `422` si no es utilizable) y solo sirve para el informe de acceso: si consta en una reserva ya pasada y en estado Hecha de ese correo y no está en la lista de excluidos del local, ese teléfono sale completo en el informe, los demás salen ocultos (`6*****22`) y se añade `otros_correos_con_tu_telefono` (`[{telefono, correo}]` con el correo oculto `m*****a@dominio`, sin nada más de esas reservas); si no se cumple, se ignora **sin avisar** y la respuesta es idéntica. En el informe público todos los teléfonos salen ocultos salvo ese. Límite de peticiones por IP y por correo: `429` con `Retry-After`. `422` si falta el correo o no es válido; `503` si el servicio no está configurado.
    3. El enlace del correo es `<PRIVACY_PAGE_URL>#kind=access&token=<token>`: el token va en el **fragmento** (no llega a los registros del servidor del frontend). La página del frontend lee `kind` y `token`, llama a `POST /privacy/link-status` `{token}` (`200 {kind, expires}` o `404`; **no consume el enlace**) y muestra un botón «Descargar».
    4. `POST /privacy/access-request/confirm` `{token}`: consume el enlace y devuelve el **ZIP** (`application/zip`, `informe.txt`, `datos.json` y un CSV por tabla). Un enlace desconocido, caducado (72 h por defecto) o ya usado da el mismo `404`. Si la generación falla (`500`) el enlace sigue vivo para reintentar.
    5. `POST /admin/privacy/client/report` (token de administrador; `401`/`403` en otro caso): cuerpo `{local_id, email | phone}` (uno solo); devuelve el ZIP completo de esa persona y deja constancia. `404` si no hay datos. El identificador va en el cuerpo, no en la URL, para que no quede en los registros de acceso.
    6. **Migración previa obligatoria:** `docs/migrations/privacy-M1-requests.sql` (tabla nueva `privacy_request`) antes de desplegar el código. Variables nuevas: `PRIVACY_PUBLIC_ENABLED`, `PRIVACY_HMAC_KEY`, `PRIVACY_PAGE_URL`, `PRIVACY_LINK_TTL_HOURS`, `PRIVACY_RATE_IP_PER_HOUR`, `PRIVACY_RATE_ID_PER_DAY`.

- **POST | api/v1/booking**, **GET | api/v1/booking/{id}**, **GET | api/v1/booking/all** (y `/all/week`, `/all/month`) (origen de la reserva, #248; v1.4.7) :
    1. Cada reserva guarda **quién la creó** en el nuevo campo `origin`: `W` web pública (por defecto, y todas las reservas existentes), `S` peluquero desde el backoffice, `O` dueña del local desde el backoffice, `A` administrador (`POST /booking/admin`). Lo fija el servidor según la sesión: **no se puede enviar en el cuerpo** de ningún endpoint (en `POST /booking/local/{id}` y `POST /booking`, un cuerpo con `origin`, `created_by` u `origin_id` da `422`; en `PUT`/`PATCH /booking/{id}` se **ignoran**, para poder reenviar lo que devolvió el `GET`). Modificar una reserva (`PUT`/`PATCH`) no lo cambia nunca.
    2. `origin` aparece en las respuestas del backoffice (`GET /booking/{id}` y los listados `/booking/all*`, para la dueña y para los peluqueros). **No** aparece en ninguna respuesta pública ni en las del cliente con el token de su reserva, ni en los emails.
    3. `created_by` (`{id, name, last_name}` del peluquero que la creó, o `null` si no la creó un peluquero) aparece **solo para la dueña** y solo en `GET /booking/{id}` y los listados; un peluquero no recibe el campo.
    4. `POST /booking` (autenticado): un peluquero crea con origen `S` y queda registrado su id; la dueña, con origen `O`. Una sesión que no es de personal del local (p. ej. el token de un cliente) recibe `403`.
    5. `GET /stats/dashboard` admite la sección opcional `origins` (`include=origins`): lista de `{origin, count, revenue}` de las reservas activas. Contrato en `docs/stats-api.md`.
    6. **Migraciones previas obligatorias, en este orden:** `docs/migrations/bookings-M2-origin.sql` (BD operacional) y `docs/migrations/warehouse-M3-origin.sql` (almacén) antes de desplegar el código nuevo.

- **PUT | DELETE | api/v1/booking/absent/{booking_id}** (estado «Ausente», #249; v1.4.6) :
    1. Endpoints nuevos para marcar (`PUT`) o deshacer (`DELETE`) que el cliente no se presentó. Requieren sesión del backoffice: la **dueña del local** (`L`) puede con cualquier reserva de su local y un **peluquero** (`W`) solo con las suyas (`403` si es de otro peluquero o de otro local; `403` también para el token de un cliente; sin token `401`; reserva inexistente `404`).
    2. `PUT` solo se puede hacer cuando la cita **ya ha terminado**, desde `C` confirmada o `D` hecha; si aún no ha terminado devuelve `409`, salvo que la **dueña** (`L`) envíe `?force=true` (un peluquero no puede forzar: el parámetro se ignora). Desde `P` pendiente o `X` cancelada devuelve `409` también con `force`. Repetirlo no cambia nada. No se envía ningún email ni aviso al cliente. Respuesta `200`: `{"id": 1, "status": {"status": "N", "name": "Absent"}}`.
    3. `DELETE` devuelve la reserva a `D` si su cita ya terminó o a `C` si no; si aún no ha terminado y otra reserva del mismo peluquero ocupó el hueco, `409`. Si la reserva no está ausente, `409`.
    4. Nuevo estado `N` (`Absent`) en `GET /booking/status` y en los campos `status` de las reservas. **Es un estado final:** una reserva ausente no se puede cancelar, modificar ni confirmar (`409`, igual que una hecha o cancelada). Los frontends que pintan o filtran por estado deben conocer `N`. `PUT`/`PATCH /booking/{id}` del local rechazan `new_status: "N"` y cualquier cambio sobre una ausente con `409`.
    5. Corrección: una reserva cancelada pasada ya no se convierte sola en `D` al listar reservas sin filtro de estado; solo las confirmadas y pendientes pasan a hechas.
    6. `GET /stats/dashboard`: `kpis` añade `no_shows`, `no_show_rate` y `lost_revenue`, `total` incluye las ausentes, `statuses` añade la clave `N` y `reminders` añade `no_show_by_consent`. Las ausentes no cuentan como activas ni como ingreso. **Migración previa obligatoria:** `docs/migrations/bookings-M1-absent-status.sql` (inserta la fila `N` en `status`) en la base de datos compartida antes de desplegar. **No marcar ausencias reales hasta que el primario ejecute también 1.4.6** (un servidor con código anterior no conoce `N`).

- **GET | api/v1/stats/dashboard**, **POST | api/v1/stats/query** y **GET | api/v1/stats/catalog** (estadísticas, #246; v1.4.5) :
    1. Endpoints nuevos, solo lectura, solo para la sesión de **local** (`L`): un peluquero (`W`) o el admin reciben `403`, sin token `401`. Contrato completo en `docs/stats-api.md`.
    2. `GET /stats/dashboard` (query: `datetime_init`, `datetime_end`, `bucket`, `worker_id`, `compare`, `include`) devuelve en una petición KPIs, evolución, estados, días de la semana, horas, servicios, peluqueros y mejores clientes (más `service_pairs` y `reminders` si se piden en `include`). Solo se calculan las secciones pedidas.
    3. `POST /stats/query` acepta una **lista cerrada** de `metrics`, `group_by` (máx. 2) y `filters`; una combinación no disponible devuelve `422` con las válidas. `GET /stats/catalog` publica listas, combinaciones, límites, `first_day` y `warehouse_synced_at`.
    4. `worker_id` o `service_id` de otro local → `404`; fecha, rango, sección o combinación no válidos → `422`; sin `WAREHOUSE_DATABASE_URI` o almacén caído → `503` genérico. Los dos servidores pueden servirla (el secundario lee el almacén del primario); `WAREHOUSE_ENABLED` solo gobierna el ETL.
    5. Nueva cabecera de respuesta `X-Stats-Cache: HIT|MISS|BYPASS` (expuesta por CORS) y `freshness.warehouse_synced_at` (los datos van como mucho ~5 min por detrás). `top_clients` devuelve solo `name`, `count`, `revenue` y `last_day`: nunca identificadores, teléfonos ni emails.
    6. Sin cambios en ningún endpoint existente.

- **Todas las respuestas de la API** (logs estructurados, #216) :
    1. Nueva cabecera de respuesta `X-Request-ID` con el `uuid` del flujo de la petición (expuesta por CORS). Sirve para dar a soporte el identificador exacto de una petición; el servidor siempre lo genera, nunca acepta el del cliente.
    2. Sin cambios en rutas, cuerpos ni códigos de estado.

- **GET | /health** (recordatorios, #133) :
    1. Sin cambios de contrato (`{"status": "ok|degraded|error|critical"}`, siempre HTTP 200). El estado del worker se calcula solo con los workers de la cola de emails (`priority,default`): el worker de recordatorios (`reminders@host`) no cuenta, ni para dar `ok` si el de emails está caído ni para degradar la API si es él quien cae. Los avisos de recordatorios van al log, no a `/health` (ver `docs/reminders.md`).

- **POST | api/v1/booking/local/{local_id}** (recordatorios, #133) :
    1. Nuevo campo opcional en el cuerpo: `reminder_opt_in` (bool). `true` = el cliente marcó la casilla de recordatorios; `false` = la rechazó de forma explícita; si se omite no se registra ninguna decisión y la reserva no recibirá recordatorios. La respuesta no cambia.
    2. El servidor guarda una copia del texto de la casilla vigente en ese momento (el de `GET /reminder/local/{local_id}/consent`); el cliente no envía el texto.
    3. Si el teléfono es un móvil utilizable, la reserva se enlaza a su cliente (por local y teléfono normalizado).
    4. La decisión se guarda en cualquier servidor, también en el secundario (donde `REMINDER_ENABLED` está apagado porque no envía): depende solo del campo, no del interruptor del servidor (#187). El vínculo con el cliente se mantiene siempre.

- **PUT | PATCH | api/v1/booking** y **PUT | PATCH | api/v1/booking/{id}** (recordatorios, #133) :
    1. Sin cambios en el contrato. Si cambia `client_tlf`, el backend actualiza el vínculo de la reserva con su cliente (el consentimiento de la reserva no cambia). El vínculo se mantiene siempre, esté o no activado el sistema de recordatorios.

- **GET | api/v1/reminder/local/{local_id}/consent** (público) :
    1. Response format
        `
        {
            "reminders_enabled": "bool",
            "consent_text": "str"
        }
        `
        - El frontend solo debe mostrar la casilla si `reminders_enabled` es `true`, con `consent_text` como etiqueta. Sin ajustes de recordatorios en el local, o con `enabled = 0`, `reminders_enabled` es `false`. Depende solo del ajuste del local (BD compartida), no del interruptor `REMINDER_ENABLED` del servidor: el primario y el secundario devuelven lo mismo (#187).

- **POST | api/v1/reminder/local/{local_id}/unsubscribe?session={token}** :
    1. Da de baja de los recordatorios el email de la reserva identificada por el token de sesión del cliente (el mismo del enlace de cancelar). Solo bloquea ese email en ese local; no afecta al teléfono ni a otros emails. Es idempotente. Respuestas: `204`, `400` (sin token), `401` (token inválido), `403` (token caducado o de otro local), `404`. Es un `POST` a propósito: el enlace del email debe llevar a una página del frontend que lo invoque.

- **PUT | api/v1/booking/local** : 
    1. Response format
        `
        {
            "local": {
                ...
                "local_settings": {
                    ...
                    "smtp_settings": [{...}, ...]
                }
            },
            "warnings": [...]
        }
        `
        - local_settings es un objeto que contiene la configuración del local, en este caso se agrega un nuevo campo smtp_settings que contiene la configuración de los servidores smtp para el envío de correos electrónicos. También contiene datos como correo de contacto, de soporte, enlace a RRSS, dominio publico, web, enlaces de confirmacion y cancelacion de reservas, etc.
        - Se agrega un campo warnings que contiene advertencias sobre la configuración del local.
        - El campo "booking_timeout" de local_settings define el tiempo en minutos que tiene el usuario para confirmar la reserva. Se usa el valor -1 para desactivar la confirmación de reserva.

- **GET | api/v1/booking/local** : 
    1. Response format
        `
        {
            ...
            "local_settings": {
                "email_contact": "str|null",
                "email_support": "str|null",
                "facebook": "str|null",
                "instagram": "str|null",
                "linkedin": "str|null",
                "maps": "str|null",
                "phone_contact": "str|null",
                "tiktok": "str|null",
                "twitter": "str|null",
                "website": "str|null",
                "whatsapp": "str|null"
                
            }
        }
        `

- **POST | api/v1/booking/local/:local_id**
    1. Request format
        `
        {
            "booking": {...},
            "email_sent": true|false,
            "session_token": "str",
            "timeout": int|null
        }
        `
        - Se agrega el email_sent que indica si se envió el correo de confirmación de la reserva y el timeout que indica el tiempo en minutos que tiene el usuario para confirmar la reserva.

