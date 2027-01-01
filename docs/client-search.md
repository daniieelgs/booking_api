# Buscador de clientes del backoffice (#267)

Para que la dueña o un peluquero encuentre a un cliente por **nombre, correo o teléfono** y vea sus datos (próxima reserva, última visita, historial) sin buscarlo en el calendario. Dos endpoints, solo para personal
del local (la dueña, rol `L`, o un peluquero, rol `W`; cualquier otra sesión recibe `403`). La lógica está en `helpers/ClientSearch.py`; el recurso, en `resources/client.py`. Contrato completo en `/openapi.json`
y `changelog.md`.

## Endpoints

- `POST /api/v1/client/search` con cuerpo `{"q": "<texto>", "limit": 20, "cursor": "<next_cursor>"}`: una página de clientes resumidos (`client_id`, `name`, `email`, `phone`, `visits`, `last_booking`, `next_booking`), de la visita más reciente
  a la más antigua. `limit`: 1–50 (20 por defecto). Sin `total`: contar costaría una pasada más. **Es un `POST` a propósito**: el texto buscado son datos personales (un nombre, un correo, un teléfono) y en una URL quedaría en los
  registros de acceso del proxy y del servidor y en el historial del navegador; en el cuerpo, no. Las respuestas llevan `Cache-Control: no-store`.
- `GET /api/v1/client/{id}?limit=20&cursor=...`: la ficha: el mismo resumen y su historial de reservas (la más reciente primero, con servicios, peluquero y el precio con el que se reservó), paginado por cursor.
- `422`: menos de 3 caracteres (o menos de 3 cifras si es un teléfono), más de 70, `limit` fuera de rango o cursor que no generó este endpoint. `429` con `Retry-After`: pasaste `CLIENT_SEARCH_RATE_PER_MINUTE`
  (120 por sesión y minuto; con espera de 300 ms entre pulsaciones salen ~200 como mucho, así que el frontend debe esperar a que se deje de teclear y cancelar la petición anterior).

## Qué busca

| El texto tiene… | Se busca… | Ejemplo |
|---|---|---|
| un `@` | el **principio** del correo | `maria.lop@gm` |
| solo cifras y separadores (`+ - . ( )` y espacios) | un **teléfono**: empieza o termina por lo escrito, con o sin el prefijo `34` | `600111`, `1222`, `+34 600 111` |
| otra cosa | un **nombre**: cada palabra escrita debe ser el principio de una palabra del nombre (en cualquier orden, hasta 5). Si es **una sola palabra**, también el principio de un correo | `lopez`, `mar lop`, `zeta` |

No se encuentra una cifra **en medio** del teléfono (`0111` no encuentra `34600111222`) ni un trozo en medio de una palabra (`ria` no encuentra `Maria`). Es a propósito: es lo que permite usar índices. Los `%` y `_` que
escriba la persona son texto, no comodines. Se ignoran mayúsculas (y, en MariaDB, acentos, por la colación). Las reservas **sin cliente** (sin teléfono utilizable: unas 166 históricas, ver #283) no se pueden buscar.

## Quién ve qué (decisión del dueño, 13/12/2026)

- **Dueña:** todos los clientes del local, con correo y teléfono.
- **Peluquero:** **solo** clientes con reservas suyas, y el nombre, correo, teléfono, visitas y reservas que salen **solo de esas reservas**. Un cliente con reservas de otro peluquero no aparece si no tiene ninguna suya;
  `GET /client/{id}` de un cliente sin reservas suyas da `403`. Nunca ve el correo o teléfono que ese cliente dio en una reserva de otro peluquero.
- **Por eso `WorkerBookingSchema` ahora incluye `client_email` y `client_tlf`** (`GET /booking/all`, `/all/week`, `/all/month`), de las reservas propias del peluquero. `GET /booking/{id}` ya los devolvía.
- Un cliente de otro local o inexistente es `404` para todos (no se revela si existe). Para la dueña, un cliente sin ninguna reserva también es `404`.

Qué es cada contador: `visits` = reservas en estado Hecha, o Confirmada/Pendiente ya terminadas (el sistema las pasa a Hecha al leerlas, así que el resultado no depende de que alguien haya abierto el calendario);
`last_booking` = la última de esas; `next_booking` = la próxima Confirmada/Pendiente que aún no ha empezado; `name`/`email`/`phone` = los de la reserva más reciente que creó (la más nueva es la que vale).

## Rendimiento

La consulta nunca recorre `booking` entero: parte de los peluqueros del local y usa el índice cubriente `ix_booking_worker_search` (`worker_id, client_name, client_email, client_id, datetime_init`, migración
`docs/migrations/search-M1-client-search-index.sql`, **antes del código**: sin ella funciona, pero lee las reservas del local fila a fila). El teléfono se busca en `client.phone_norm` (índice único con `local_id` primero).

**Medición (proxy, SQLite):** 6 locales × 24 000 reservas en 18 meses (144 000 reservas, 36 000 clientes; unas 2× las de Sublime), buscando como la dueña de un local:

| Búsqueda | p50 | p95 |
|---|---|---|
| nombre `garcia` | 41 ms | 48 ms |
| nombre `mar lop` | 35 ms | 39 ms |
| correo `maria.lopez12` | 30 ms | 39 ms |
| teléfono `600123` / final `4567` | 24 ms / 23 ms | 32 ms / 28 ms |
| peluquero, nombre `garcia` | 16 ms | 23 ms |

Sin el índice, el mismo nombre costaba ~230 ms; con un `JOIN` a `client` y sin índice, ~415 ms (la medición dejó fuera esas dos formas). **No es una medición de MariaDB**: el presupuesto de p95 < 100 ms se confirma
en la réplica de staging con `python scripts/client_search_bench.py --local <id> --queries garcia,"mar lop",maria@,600123` (imprime tiempos y `EXPLAIN`; solo lectura). Si superara el presupuesto, el siguiente paso sería
un `FULLTEXT` sobre `client_name` (no se hace hasta medir).

## Logs y datos personales

El texto buscado **nunca** va a los logs (solo su longitud, el campo, el nº de resultados y la duración): `client.searched` (`role`, `field`, `query_length`, `results`, `more`) y `client.viewed` (`client_id`).
`client.search_rate_limited` al pasar el límite, y `client.search_failed` si falla la BD (solo el tipo de error: su mensaje llevaría el texto buscado). Ambos eventos registran quién consulta (`role`, `worker_id`). El limitador **deja pasar** si Redis no responde (`ratelimit.unavailable_open`, ERROR): son endpoints autenticados que no envían correo, y la disponibilidad del backoffice
pesa más; los de privacidad, en cambio, rechazan (`docs/privacy-requests.md`). La actividad 1 del registro de actividades (RAT) recoge a quién se muestran estos datos y cómo se limitan.

## Despliegue

1. Aplicar `search-M1-client-search-index.sql` (primario; fuera del horario de apertura; aditiva).
2. Desplegar el código y reiniciar `web`. Variable opcional: `CLIENT_SEARCH_RATE_PER_MINUTE`.
3. Frontend: buscador con espera al dejar de teclear y cancelación de la petición anterior, ficha de cliente, y los nuevos campos del peluquero en el calendario.
