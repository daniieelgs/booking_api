# API de estadísticas (`/stats`) — contrato (#246)

Contrato de la API que lee **solo del almacén de datos** (`booking_dw`, ver `docs/warehouse.md`) y nunca de `booking`. Este documento se revisa **antes** de implementar: lo que más cuesta cambiar después es la forma de la respuesta. Estado: **propuesta, sin código**.

Reglas generales (de `CLAUDE.md`): solo datos, el frontend dibuja; el `local_id` sale **siempre del token**, nunca de la URL ni del cuerpo; `401` credenciales ausentes o caducadas, `403` sin permiso, `404` el recurso no existe.

## Resumen

| Endpoint | Qué hace |
|---|---|
| `GET /stats/dashboard` | La pantalla Estadísticas completa en una petición; el frontend elige las secciones con `include`. |
| `POST /stats/query` | Una consulta con métricas, agrupaciones y filtros de una lista cerrada. |
| `GET /stats/catalog` | Qué métricas, agrupaciones, secciones y límites existen y hasta cuándo está sincronizado el almacén. |

Los tres son de solo lectura y no cambian ningún dato. No se usa GraphQL: el frontend elige qué pide con `include` y con la lista blanca de `/stats/query`, y el servidor decide qué calcula y cachea (decisión del dueño, 12/12).

## Permisos

| Quién | Resultado |
|---|---|
| Local (`L`, JWT de refresco como el resto del backoffice) | Todo su local. `worker_id` solo **filtra**. |
| Peluquero (`W`) | `403` (la gestión no le enseña Estadísticas). Abrirlo a «solo sus cifras» es un cambio posterior y aditivo. |
| Admin (`A`) o sin local | `403`. |
| Sin token / caducado | `401`. |
| `worker_id` o `service_id` de otro local | `404` (no existe para ese local), nunca datos del otro. |

## Parámetros comunes del rango

| Parámetro | Valores | Notas |
|---|---|---|
| `datetime_init`, `datetime_end` | `YYYY-MM-DD HH:MM:SS`, como `/booking/all` | Los resúmenes son de **grano día**: se usa solo la fecha, ambos extremos incluidos. Si falta `datetime_init` = primera reserva del local; si falta `datetime_end` = hoy + 60 días (la vista «Total» de la gestión). |
| `bucket` | `day`, `month` | Tramo de la evolución. Por defecto `day` si el rango dura ≤ 62 días y `month` si no. |
| `worker_id` | entero, opcional | Filtra a un peluquero. `0` = reservas sin asignar. |

Fechas en la hora de pared de la zona del local (`LocalModel.location`), como todo `datetime` de la BD.

## `GET /stats/dashboard`

Parámetros: los comunes, más

| Parámetro | Valores | Notas |
|---|---|---|
| `compare` | `none` (por defecto), `previous` | `previous` devuelve también las mismas cifras del periodo anterior. Si el rango es un **mes natural entero** → el mes natural anterior; un **año natural entero** → el año anterior; en otro caso, el rango inmediatamente anterior de igual duración en días. La respuesta dice qué rango usó. «Total» no se compara (`compare` se ignora). |
| `include` | lista separada por comas | Secciones que se piden y que el servidor calcula. Por defecto: `kpis,series,statuses,weekdays,hours,services,workers,top_clients` (la pantalla actual). Opcionales: `service_pairs`, `reminders`, `origins`. Una sección desconocida → `422`. |

### Respuesta `200`

Solo aparecen las secciones pedidas. Las cifras son de ejemplo; importa la forma.

```json
{
  "range":   { "datetime_init": "2026-01-01", "datetime_end": "2026-12-31", "bucket": "month", "worker_id": null },
  "freshness": { "warehouse_synced_at": "2026-12-12T17:05:31", "cached": false },
  "kpis": {
    "total": 4600, "active": 4190, "cancelled": 393, "no_shows": 17, "no_show_rate": 0.0040, "lost_revenue": 255.00,
    "revenue": 68950.00, "avg_ticket": 16.46,
    "booked_minutes": 131400, "booked_minutes_to_date": 124300,
    "capacity_minutes": 210000, "occupancy": 0.59, "occupancy_to_date": 0.62,
    "clients": 812, "new_clients": 270, "repeat_clients": 540,
    "lead_days_avg": 4.2, "avg_duration_minutes": 31.4,
    "days_with_bookings": 268, "bookings_per_worked_day": 15.6,
    "best_day": { "date": "2026-06-20", "count": 28 },
    "first_booking": "2024-01-08"
  },
  "compare": {
    "range": { "datetime_init": "2025-01-01", "datetime_end": "2025-12-31", "rule": "previous_year" },
    "kpis": { "total": 4100, "active": 3800, "...": "mismas claves que kpis" }
  },
  "series":   [ { "key": "2026-01", "count": 371, "cancelled": 30, "revenue": 6105.00, "booked_minutes": 11200 } ],
  "statuses": { "C": 206, "P": 0, "D": 3984, "X": 393 },
  "weekdays": [ { "weekday": "MO", "count": 0, "revenue": 0.00 } ],
  "hours":    [ { "hour": 9, "count": 410, "booked_minutes": 12300 } ],
  "services": [ { "name": "Corte caballero", "count": 2100, "revenue": 31500.00, "booked_minutes": 63000, "revenue_per_hour": 30.00 } ],
  "workers":  [ { "id": 1, "name": "Eva", "last_name": "Flores", "count": 3800, "revenue": 61000.00, "booked_minutes": 99000, "occupancy": 0.64 } ],
  "top_clients": [ { "name": "Marc Soler", "count": 14, "revenue": 220.00, "last_day": "2026-11-28" } ],
  "service_pairs": [ { "a": "Corte caballero", "b": "Barba", "count": 640 } ],
  "reminders": { "by_channel": [ { "channel": "email", "total": 3916, "statuses": { "sent": 3900, "failed": 12, "unsubscribed": 4 } } ],
                 "consent": { "accepted": 2100, "rejected": 300, "unknown": 1790 } }
}
```

### Definiciones (las de la gestión actual, `private/backend-necesidades-gestion.md` §5.3)

- **Activa:** estado distinto de `X` (cancelada) y `N` (ausente). Todo cuenta solo reservas activas salvo `total`, `cancelled`, `no_shows`, `lost_revenue` y `statuses`, que cuentan todas.
- **Ausencias (#249):** `no_shows` = reservas en estado `N`; `no_show_rate` = `no_shows / (active + no_shows)` (`null` sin reservas; las reservas futuras entran en `active`, así que un rango que llegue al futuro diluye la tasa: para una tasa limpia pide un rango ya pasado o usa `reminders.no_show_by_consent`, que solo mira citas pasadas); `lost_revenue` = precio de los servicios de las ausentes. Una ausencia **no** suma a `revenue`, a la ocupación, a las series, horas, servicios ni a las visitas de un cliente. `total = active + cancelled + no_shows`; `statuses` incluye la clave `N`.
- **Periodo:** una reserva pertenece al rango por `datetime_init`, no por solape.
- **`revenue`:** suma de precios de los servicios de las activas, con el precio **congelado** al cerrar la reserva. **`avg_ticket`** = ingresos / reservas activas (`0` si no hay).
- **`occupancy`:** `booked_minutes / capacity_minutes`, con `capacity_minutes` = horario de apertura menos días cerrados, por peluquero (`sum_capacity_day`). `null` si la capacidad es `0`. `occupancy_to_date` usa solo hasta hoy, para año y total.
- **`clients`, `new_clients`, `repeat_clients`:** clientes distintos por `client_id`. **Las reservas sin cliente enlazado (teléfono inválido o sin local resoluble) cuentan en todo menos aquí**, así que `clients` puede ser menor que el nº de reservas distintas. Meses y años naturales enteros salen de los valores congelados; un rango libre se calcula sobre `fact_booking` acotado.
- **`series`:** `key` = `YYYY-MM-DD` con `bucket=day` y `YYYY-MM` con `bucket=month`; **se devuelven también los tramos vacíos** (con ceros).
- **`weekdays`:** siempre los 7, lunes primero, claves `MO TU WE TH FR SA SU`. **`hours`:** solo las horas con reservas, ordenadas.
- **`services`:** agrupado por **nombre** (el mismo servicio existe una vez por grupo de trabajo), ordenado por `count` y luego por `revenue`. `revenue_per_hour` = ingresos / (minutos / 60).
- **`workers`:** `id` `0` = sin asignar (`name` `null`). El nombre es del empleado, no del cliente.
- **`top_clients`:** los 8 con más reservas (a igualdad, más ingresos). Se calcula desde `fact_booking` (por `client_ref`). `client` **no guarda nombre**: el nombre se lee de `booking.client_name` de la última reserva de cada uno de esos 8 clientes (`WHERE client_id IN (...)`, uniendo con `client.local_id` para comprobar la pertenencia). Es la **única lectura de la base operacional** de toda la API y solo ocurre si se pide `top_clients`. Un cliente sin reservas ya borradas por retención sale como `"Cliente anonimizado"` y **no se devuelve ningún identificador, teléfono ni email**. `last_day` es la fecha (no la hora) de su última reserva activa.
- **`service_pairs`:** los 10 pares más frecuentes.
- **`origins` (#248):** lista de `{origin, count, revenue}` con las reservas activas e ingresos según quién las creó: `W` web pública, `S` peluquero desde el backoffice, `O` dueña desde el backoffice, `A` administrador. Solo salen los orígenes que aparecen; las reservas anteriores a #248 son todas `W`. Con `worker_id` se calcula sobre `fact_booking`. No incluye *qué* peluquero la creó: ese dato no se copia al almacén.
- **`reminders`:** `by_channel[].statuses` son los estados de `reminder_status` presentes (el catálogo puede crecer sin cambiar el contrato); `no_show_by_consent` (`accepted`/`rejected`/`unknown` → `bookings`, `no_shows`, `rate`) compara la tasa de ausencias de las citas ya pasadas (confirmadas, hechas o ausentes) según la casilla de recordatorios; `consent` cuenta reservas activas: `unknown` incluye las que no tienen respuesta.
- **Filtro `worker_id`:** las secciones que no tienen resumen por peluquero (`statuses`, `hours`, `kpis` de clientes, `service_pairs`, `reminders`, `origins`) se calculan sobre `fact_booking` acotado al rango y al local; sin filtro salen de los resúmenes.
- **Parámetros de query desconocidos** se ignoran (comportamiento estándar de webargs en toda la API); los valores no válidos de los conocidos dan `422`.
- **`lead_days_avg`:** media de `datetime_init − datetime_created` en días, solo donde la creación es anterior al inicio.

### Rangos y límites (propuesta, a confirmar con datos reales)

| Límite | Valor |
|---|---|
| Rango máximo con `bucket=day` | 400 días |
| Rango máximo con `bucket=month` | 120 meses |
| `datetime_end < datetime_init` | `422` |
| Secciones y filas | `top_clients` 8, `service_pairs` 10, el resto sin tope porque son cientos de filas |

## `POST /stats/query`

Para lo que el dashboard no trae. **Nada es texto libre**: métricas, agrupaciones y filtros son valores de una lista cerrada; no hay SQL, expresiones ni nombres de columna del cliente.

```json
{
  "datetime_init": "2026-01-01", "datetime_end": "2026-06-30",
  "metrics":  ["bookings", "revenue", "booked_minutes"],
  "group_by": ["month", "service"],
  "filters":  { "worker_id": 3, "status": ["C", "D"] },
  "order_by": { "metric": "revenue", "direction": "desc" },
  "limit": 50
}
```

Respuesta:

```json
{ "columns": ["month", "service", "bookings", "revenue", "booked_minutes"],
  "rows": [ ["2026-01", "Corte caballero", 310, 4650.0, 9300] ],
  "labels": { "service": { "12": "Corte caballero" } },
  "range": { "datetime_init": "2026-01-01", "datetime_end": "2026-06-30" },
  "freshness": { "warehouse_synced_at": "2026-12-13T02:05:00", "cached": false },
  "total_rows": 12, "truncated": false }
```

| Lista cerrada | Valores |
|---|---|
| `metrics` | `bookings`, `cancelled`, `revenue`, `booked_minutes`, `avg_ticket`, `occupancy` |
| `group_by` (como mucho 2) | `day`, `week`, `month`, `year`, `weekday`, `hour`, `worker`, `service`, `status` (`week` = lunes de la semana, `YYYY-MM-DD`; solo uno de `day`/`week`/`month`/`year`) |
| `filters` | `worker_id`, `service_id`, `status` (lista de `C P D X`) |

No toda combinación se puede servir desde un resumen (por ejemplo `hour × service` no existe). Las combinaciones válidas están en `GET /stats/catalog`; solo se devuelven los grupos con datos (sin tramos vacíos, a diferencia de `series`); `labels` traduce los ids de `worker` y `service` a su nombre. Una combinación no soportada devuelve `422` con la lista de las válidas en vez de recorrer `fact_booking`. `limit` por defecto 100, máximo 500; `truncated: true` si se cortó.

## `GET /stats/catalog`

Sin parámetros. Devuelve las métricas, agrupaciones, filtros, secciones de `include`, combinaciones válidas de `/stats/query`, los límites de arriba, `first_day` (primera fecha con datos del local) y `warehouse_synced_at`. El frontend lo usa para construir selectores sin tener nada fijado a mano.

## Comportamiento común

- **Frescura:** los datos van como mucho `WAREHOUSE_ETL_INTERVAL_S` (5 min) por detrás; `freshness.warehouse_synced_at` lo dice.
- **Caché (Redis):** clave = local + petición normalizada + versión del almacén que sube el ETL, así que nunca sirve datos viejos tras una sincronización. *Single-flight*: cien peticiones iguales a la vez calculan una. Cabecera `X-Stats-Cache: HIT|MISS|BYPASS` (`BYPASS` = sin caché: Redis caído, `STATS_CACHE_TTL_S=0` o `/stats/catalog`); Redis caído nunca rompe la API. Variables: `STATS_CACHE_TTL_S`, `STATS_LOCK_TTL_S`, `STATS_LOCK_WAIT_S`, `STATS_CACHE_MAX_BYTES` (una respuesta mayor no se cachea: el Redis es el de la cola de emails, con `noeviction`), `STATS_MAX_DAYS`, `STATS_MAX_MONTHS`, `STATS_QUERY_DEFAULT_ROWS`, `STATS_QUERY_MAX_ROWS`.
- **Qué servidor la sirve:** cualquiera que tenga `WAREHOUSE_DATABASE_URI`. `WAREHOUSE_ENABLED` solo gobierna el ETL, no esta API: el secundario lee el almacén del primario (misma MariaDB, mismo usuario) con `WAREHOUSE_ENABLED` apagado, sin ejecutar un segundo ETL.
- **Protección:** conexión y `max_statement_time` propios del almacén; si no responde → `503` genérico, sin tocar `booking`.
- **Errores:** `401`, `403`, `404`, `422` (validación: fecha, rango, `include`, combinación), `429` (más de `RATE_LIMIT_STATS_PER_MINUTE` consultas por minuto del mismo local, con `Retry-After`; `docs/rate-limits.md`), `503` (sin `WAREHOUSE_DATABASE_URI` o almacén inaccesible), `500` genérico con `DEBUG` apagado. El límite por token (`429`) llegará con #204.
- **Logs:** una línea por petición con el nombre de la ruta, secciones pedidas, duración y acierto de caché; nunca nombres de cliente.

## Riesgos y límites conocidos

- **La caché comparte Redis con la cola de emails (#265).** Ese Redis corre con `noeviction` y 256 MB: si se llenara, rechazaría las escrituras, también las que encolan el email de una reserva. Hoy está acotado por el TTL (`STATS_CACHE_TTL_S`), el tamaño máximo por entrada (`STATS_CACHE_MAX_BYTES`), la normalización del `limit` y del orden de métricas en la clave, y porque un fallo al guardar no repite el cálculo. **No hay tope del número de entradas ni límite de peticiones por token**: un local autenticado (o un token robado) podría llenarlo variando fechas y filtros. Con un solo local el riesgo es muy bajo; crece con más clientes o más usuarios de la API.
- **Qué hacer antes de que importe:** que el límite de peticiones de #204 cubra también `/stats/*`; medir en producción el número de claves `stats:*` y la memoria del Redis; y, si el uso crece, mover la caché a un Redis propio (`allkeys-lru`, sin AOF), que es lo que propone #265 (y serviría también a la caché de lecturas públicas de #200). Otra base de datos lógica dentro del mismo Redis no sirve: la memoria y la política de expulsión son de la instancia.
- **Nombres en la caché.** `top_clients` se cachea hasta 5 minutos con los nombres de los clientes, y esa entrada puede quedar en el AOF hasta el siguiente *rewrite* aunque la purga ya los haya anonimizado en la base de datos. Impacto bajo; consta en `retention.md`.
- **Ocupación del pasado aproximada.** La capacidad (`sum_capacity_day`) se calcula con el horario y los peluqueros **actuales**, porque no hay histórico de horarios (`warehouse.md`): si cambia el horario, la `occupancy` de días ya pasados es una aproximación.
- **Latencia desde el secundario.** Cada consulta al almacén cruza la red hasta el primario (unos 30 ms de ida y vuelta): un dashboard completo en frío tarda unos 2,4 s (medido el 13/12/2026 con los datos reales; `kpis` y `top_clients` son lo más lento) y después sale de la caché. En el primario, junto a la base de datos, es bastante menos.

## Decisiones

1. **`lead_days_avg` y clientes de un rango libre** no están en los resúmenes: hay que leer `fact_booking` acotado por `(local_id, datetime_init)` (unos 12 000 filas en total hoy, milisegundos). Alternativa: guardar la suma de antelaciones en `sum_day` (cambio de esquema y del ETL). **Aplicado:** se lee `fact_booking` acotado, sin migración.
2. **Rangos máximos** de la tabla anterior: configurables por entorno; revisarlos midiendo en producción tras el despliegue.
3. **`top_clients`** devuelve `last_day` (fecha) en vez de `last` (fecha y hora) porque el almacén guarda días (aprobado).
4. **Rol `W`:** `403` por defecto; abrir «solo sus cifras» queda para más adelante y sería aditivo.
5. **Estadísticas que dependen de otros issues:** origen de la reserva (#248) y ausencias (#249) se añadirán como métricas y secciones nuevas sin romper este contrato.
