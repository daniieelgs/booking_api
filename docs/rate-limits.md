# Límites de peticiones y protección anti-abuso

Qué protege la API de un script que la sature o llene la agenda de reservas falsas (#204), cómo activarlo sin riesgo y qué vigilar. Todo es configurable por entorno
(`globals.py`, `.env.example`). Los límites por IP que responden `429` **están apagados por defecto**; los topes que protegen los recursos del servidor (tamaño del cuerpo,
colas y clientes lentos) actúan desde el despliegue (ver «Protección de recursos»).

## Qué hay

| Protección | Dónde | Por defecto | Respuesta |
|---|---|---|---|
| Límite por IP en lecturas y escrituras públicas | `helpers/RequestLimits.py` (gancho `before_request`) | `RATE_LIMIT_MODE=off` | `429` + `Retry-After` |
| Límite por IP, más estricto, en la reserva pública (`POST /booking/local/{id}`) | igual | 20 por hora | `429` + `Retry-After` |
| Tope de reservas activas por teléfono y por correo en la reserva pública | `helpers/ContactLimits.py` | `BOOKING_MAX_ACTIVE_PER_CONTACT=0` (apagado) | `409` |
| Rango máximo de fechas en las lecturas públicas de reservas | `helpers/DataController.py` | 62 días (`PUBLIC_BOOKING_RANGE_MAX_DAYS`) | `422` |
| Límite por local en `/stats/*` (ya no depende de la IP del salón) | `resources/stats.py` | 120 por minuto (`RATE_LIMIT_STATS_PER_MINUTE`), siempre activo | `429` |

Ya existían, y no cambian: los límites de los endpoints de privacidad (`docs/privacy-requests.md`) y el del buscador de clientes (`docs/client-search.md`).

## Límite por IP (`RATE_LIMIT_MODE`)

Cubos, todos por IP (las IPv6 se agrupan por /64) y con ventana fija en Redis:

| Cubo | Qué entra | Límite (variable) | Ventana |
|---|---|---|---|
| `read` | `GET`/`HEAD` | 240 (`RATE_LIMIT_PUBLIC_READ_PER_MINUTE`) | 1 min |
| `write` | `POST`/`PUT`/`PATCH`/`DELETE` | 30 (`RATE_LIMIT_PUBLIC_WRITE_PER_MINUTE`) | 1 min |
| `booking-create` | `POST /booking/local/{id}` | 20 (`RATE_LIMIT_BOOKING_CREATE_PER_HOUR`) | 1 h |
| `login` | `POST /local/login` (dueña y peluqueros) | 30 (`RATE_LIMIT_LOGIN_PER_HOUR`) | 1 h |
| `files` | `/public/...` (imágenes) | 1200 (`RATE_LIMIT_FILES_PER_MINUTE`) | 1 min |

- Con un token válido del salón o de administrador en `Authorization: Bearer` (el de una reserva pública no cuenta), `read` y `write` usan otro cubo con el límite multiplicado por `RATE_LIMIT_AUTH_FACTOR` (5): el
  personal del salón comparte IP. Una cabecera inventada no sube el límite (se comprueba la firma, sin consultar la BD). `booking-create` y `login` no distinguen el token (el login no tiene otro freno contra adivinar contraseñas).
- Exentos: `/health`, `/version`, la documentación de OpenAPI y `OPTIONS` (CORS). Los endpoints de privacidad también entran (sus límites propios se suman). Un límite en `0` desactiva su cubo.
- Si Redis falla, **deja pasar** y registra `ratelimit.unavailable_open`: las lecturas públicas no se caen por el limitador. El limitador usa su propio cliente de Redis (timeouts de 0,2 s, sin reintentos) y, tras un fallo, se salta Redis 10 s, para no retener a cada petición.
- Ventana fija: en el cambio de ventana puede pasar hasta el doble del límite en dos ventanas seguidas (40 reservas en dos minutos como máximo en `booking-create`). Es aceptable como freno de abuso.
- Las IPv4 que llegan como `::ffff:a.b.c.d` (socket de doble pila) se cuentan como la IPv4, no como un /64 compartido.
- El `429` lleva `Retry-After` (segundos); está en `expose_headers` de CORS para que el frontend pueda leerlo.

### Activarlo (en este orden)

1. **Comprobar la IP del cliente.** Detrás de un proxy inverso (el secundario), `TRUSTED_PROXIES` debe ser el número de proxies de confianza; si no, todos los clientes
   parecen venir del proxy y comparten cubo. Mira `ip` en las líneas `http.request`: debe ser la del cliente, no la del proxy.
2. **Modo `log`** unos días (`RATE_LIMIT_MODE=log`, reinicio de `web`): cuenta y registra `ratelimit.would_limit` (una línea por IP, cubo y minuto) sin bloquear a nadie.
   Si salen IPs legítimas (redes móviles con una IP compartida por muchos usuarios, o la del propio salón), sube el límite de ese cubo antes de pasar a `enforce`.
3. **Modo `enforce`** (`RATE_LIMIT_MODE=enforce`): responde `429`. **El frontend debe tratar el `429`** (mensaje «inténtalo de nuevo en unos segundos» y respetar `Retry-After`)
   antes de activarlo.
4. Para apagarlo: `RATE_LIMIT_MODE=off` y reiniciar `web`. Un valor desconocido equivale a `off`.

## Techo anti-flood por IP (`RATE_LIMIT_FLOOD_MODE`)

Un segundo límite, con modo propio (`off` por defecto | `log` | `enforce`), pensado solo para cortar ráfagas: `RATE_LIMIT_FLOOD_PER_10_SECONDS` (300) peticiones por IP cada
10 s, sumando todos los endpoints. Ningún frontend legítimo se acerca, así que **puede activarse antes de que los frontends traten el `429`**, a diferencia de `RATE_LIMIT_MODE`.

- Exentos: `OPTIONS` y `/health`. Las imágenes (`/public/...`) tienen su propio techo, `RATE_LIMIT_FLOOD_FILES_PER_10_SECONDS` (600). Responde `429` + `Retry-After`.
- Las peticiones que rechaza **no escriben línea `http.request`** (para no llenar el disco): queda una `ratelimit.limited` (`bucket: ip-flood`, con la `ip`) por IP y minuto.
  Por eso la telemetría no las cuenta: vigila ese evento.
- Activarlo: primero `TRUSTED_PROXIES` correcto (si no, todos los clientes comparten la IP del proxy y se cortan entre sí), luego `log` unos días, y `enforce`. Reinicia `web`.

## Protección de recursos (actúa sin activar nada)

Un límite por IP no basta si el ataque llega desde muchas IPs: estos topes hacen que la API rechace el exceso en vez de caerse.

| Protección | Dónde | Por defecto | Respuesta |
|---|---|---|---|
| Cuerpo máximo de una petición | `MAX_UPLOAD_BYTES` (app y `LimitRequestBody` de Apache) | 16 MB | `413` |
| Cuerpo máximo sin sesión del salón o de administrador | `MAX_ANONYMOUS_BODY_BYTES` | 128 KB | `413` (`411` si no declara `Content-Length`) |
| `/health` cacheado | `HEALTH_CACHE_SECONDS`, como mucho 3 s para la base de datos y Redis | 3 s | igual que siempre |
| Espera máxima en cola (primario) | `WSGI_QUEUE_TIMEOUT` | 10 s | `504` + `Retry-After` |
| Cola de conexiones (primario) | `WSGI_LISTEN_BACKLOG` (hilos: `WSGI_PROCESSES` × `WSGI_THREADS`, 1 × 15) | 64 | `503` + `Retry-After` |
| Clientes lentos (primario) | `Timeout` y `RequestReadTimeout` de la plantilla de Apache | 60 s; cabeceras 10-30 s | `408` o conexión cerrada |
| Concurrencia del secundario | `WEB_SERVER=gunicorn` (`GUNICORN_WORKERS` 2, `GUNICORN_THREADS` 8, `GUNICORN_BACKLOG` 64, `GUNICORN_CONNECTIONS` 100) | `flask run` si no se pide | espera o conexión rechazada |
| Rotación de logs de Docker | `x-logging` en los dos Compose | 5 × 20 MB por contenedor | — |

- Las variables `WSGI_*`, `GUNICORN_*`, `WEB_SERVER` y `MAX_UPLOAD_BYTES` van en el fichero de entorno de Compose (`docker/.env`, `docker/.env2`). El arranque del contenedor carga después el `.env` de la raíz, que **gana** si define las mismas (también `FLASK_DEBUG`): revísalo.
- El `503`, el `504` y el `413` que genera Apache llevan CORS: el navegador ve el código en vez de un error de red. Un frontend puede tratarlos como el `429`.
- `queue-timeout` solo actúa cuando un hilo queda libre. Si **todos** se quedan colgados sin límite (la base de datos deja de responder), las peticiones esperan hasta `Timeout`.
- Límites de lo que esto cubre: un ataque que sature el ancho de banda o la pila TCP del servidor no se puede frenar desde la aplicación (haría falta un firewall o una CDN).

## Tope de reservas activas por contacto (`BOOKING_MAX_ACTIVE_PER_CONTACT`)

Solo en la reserva **pública**: si el teléfono (normalizado, la misma identidad `client` de los recordatorios) o el correo (sin distinguir mayúsculas) ya tienen ese número
de reservas **pendientes o confirmadas que aún no han terminado** en el local, la nueva se rechaza con `409` y un mensaje genérico (que no dice cuál de los dos coincidió).
El personal del local no tiene este tope, y las reservas que crea desde el backoffice (o el administrador) **no cuentan** para el cupo del cliente: solo cuentan las hechas en la web. Valor orientativo: 5 (una familia que reserva junta cabe). `0` = apagado.

Es un tope blando: peticiones simultáneas del mismo contacto pueden pasarse (hasta tantas como quepan en el límite por IP). El solape de un mismo peluquero no depende de esto (lock + BD).

Límites conocidos, a tener en cuenta antes de activarlo:

- **El correo y el teléfono no están verificados**: alguien podría reservar varias veces con los de otra persona y agotar su cupo hasta que esas citas pasen. Por eso un tope holgado (5 o más) y el límite por IP de `booking-create` van juntos.
- Un tercero que conozca un teléfono o correo puede comprobar, probando a reservar, si ya llega al tope.
- Se evade variando el correo (`a+1@x.es`, `a+2@x.es` cuentan como distintos) o con un teléfono que no sea un móvil utilizable (no se compara). Frena el uso casual, no a un abusador decidido.

## Rango de fechas en las lecturas públicas

`GET /booking/local/{id}`, `/week` y `/month` aceptan como máximo `PUBLIC_BOOKING_RANGE_MAX_DAYS` días (62) entre el inicio y el final: más es `422`. `days` (semana) se
valida como entero de 1 a 31 (antes, indicarlo daba un `500`). Los listados del personal (`/booking/all...`) no tienen tope: la dueña consulta el historial.

## Anti-bots

Un campo trampa o un captcha en el formulario de reserva **no está implementado**: necesita cambios en la web y decidir el proveedor (el captcha envía datos a un tercero y
afecta al texto legal). Con los límites anteriores un script queda acotado; queda a valorar con el dueño si hace falta más.

## Datos personales

- Las respuestas públicas de reservas solo llevan `id`, `datetime_init`, `datetime_end` y el peluquero (nombre, imagen): nunca nombre, teléfono ni correo del cliente
  (`PublicBookingSchema`; hay tests).
- El log de peticiones (`http.request`) no guarda cuerpos, solo ruta, estado, duración e IP; los mensajes de error se redactan (`docs/logging.md`). Un test rechaza una
  reserva por el tope de contacto y comprueba que ni el nombre, ni el correo, ni el teléfono llegan a ninguna línea de log.
- El limitador guarda las claves con SHA-256 truncado, nunca la IP en claro, y caducan con su ventana.

## Qué vigilar

- `ratelimit.limited` / `ratelimit.would_limit` en los logs: ¿IPs legítimas?, ¿picos a ciertas horas?
- `ratelimit.unavailable_open`: Redis no responde al limitador (el techo anti-flood también deja pasar).
- `429` en `http.request` (telemetría, `docs/telemetry.md`): si suben justo tras un anuncio o un pico, sube el límite.
