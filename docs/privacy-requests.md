# Derechos de acceso y supresión (#223, #224)

Un cliente puede pedir desde el frontend **el informe de sus datos** (acceso, art. 15 RGPD; #223) y, cuando exista #224, **que se borren** (supresión, art. 17). El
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
   `PRIVACY_PAGE_URL#kind=access&token=...` al mismo correo. El token va en el fragmento (`#`): no llega a los registros del servidor del frontend ni al `Referer`.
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

Hoy **solo por correo**. El teléfono (WhatsApp) espera a #132: un `phone` en la solicitud pública da `422`. Antes de abrir ese canal hay que aplicar al teléfono la misma regla de «ficha compartida
entre dos personas» que ya rige para el correo (hoy el endpoint de administrador por teléfono entrega todas las reservas de esa ficha, incluidas las de quien comparte el número, #172).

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
**cifrado** (Fernet, `CRYPTO_KEY`) en `identifier_enc`, porque al confirmar hay que saber de quién son los datos; se pone a NULL al consumirse, fallar o caducar (la purga
diaria, paso `tokens`, limpia los caducados y los marca `expired`). El correo viaja en los argumentos de la tarea de Celery hasta que se ejecuta (el broker es privado; Celery no guarda
resultados) y los logs no lo llevan (solo ids y resultado, `docs/logging.md`; las señales de Celery registran el nombre de la tarea, no sus argumentos). Cambiar `PRIVACY_HMAC_KEY` no rompe nada, pero el HMAC de las solicitudes anteriores deja de coincidir.

## Activar (por orden)

1. Aplicar `docs/migrations/privacy-M1-requests.sql` **antes** del código (BD compartida; es aditiva).
2. Definir `PRIVACY_HMAC_KEY` (aleatoria y larga) y `PRIVACY_PAGE_URL` (página del frontend) en el entorno de la API y del worker; reiniciar `web` y `worker`.
3. Probar primero el endpoint de administrador con un cliente de prueba y, en el secundario o en staging (`docs/staging.md`), el flujo completo con un correo permitido.
4. Cuando el frontend tenga el formulario y la página de descarga: `PRIVACY_PUBLIC_ENABLED=1` y reiniciar. Apagarlo: ponerlo a `0` y reiniciar.

## Pendiente de decidir

- **Cuánto se conserva `privacy_request`** (son datos seudónimos que prueban que se atendió el derecho). Propuesta: 3 años; aún sin purga.
- Entrega por WhatsApp del enlace (#132).
