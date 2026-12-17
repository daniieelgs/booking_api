# Telemetría técnica (#225)

Métricas técnicas **para quien administra el sistema** (no para los locales ni para sus dashboards): qué local consume más, a qué horas está más activo el servidor, qué endpoints se usan y tardan más, si hoy se
responde más lento que hace una semana y cuándo es mejor hacer mantenimiento. Decisión del dueño (13/12/2026): **no entra en `/stats/*`** (ese es el contrato de los dashboards de los locales) y el diseño deja la
puerta abierta a Grafana, Prometheus y Loki. Programa de datos: #212.

## Cómo funciona

```
API ──► logs JSON (app-AAAA-MM-DD.jsonl)  ┐
Celery ► logs JSON (celery-…, reminders-…) ┼─► agregación horaria (Celery, cola warehouse, cada 5 min) ─► tel_http_hour / tel_booking_hour / tel_task_hour
Redis ─► profundidad de colas (cada minuto) ┤                                                          ─► tel_queue_hour
/health ► estado (cada minuto)              ┘                                                          ─► tel_health_hour
```

- **Fuente: los logs.** La línea `http.request` ya traía método, ruta (plantilla, sin ids), estado, duración y `local_id`. Se le añaden `data.db_ms` y `data.db_queries` (tiempo y número de consultas a la BD de la petición,
  `helpers/RequestMetrics.py`) y ya llevaba `data.response_bytes`. Además se leen `booking.created`, `booking.lock_waited` (nuevo: la reserva tuvo que esperar al candado de Redis), `booking.lock_timeout`,
  `booking.slot_conflict` y `task.finished|failed|retry`. Nada más: la IP, el `uuid`, el mensaje y el resto de `data` no se leen.
- **Agregación fuera de la petición** (`helpers/Telemetry.py`): una tarea de Celery (`telemetry_aggregate`, cola `warehouse`, misma que el ETL) lee lo nuevo de cada fichero de log desde el último desplazamiento guardado
  (`tel_log_offset`) y suma por hora. La petición solo paga dos lecturas de reloj por consulta (medido: ~9 µs por consulta, ~0,1 ms por petición típica; la agregación no toca la API).
- **Exactamente una vez.** Las sumas y el nuevo desplazamiento se confirman en la **misma transacción**, con la fila del desplazamiento bloqueada (`FOR UPDATE`): dos ejecuciones a la vez no suman dos veces, y un fallo a
  medias no deja nada a medias. Una línea a medias al final del fichero espera a la siguiente pasada.
- **Reprocesar un tramo no duplica:** `python scripts/telemetry_aggregate.py --reprocess-from AAAA-MM-DD` borra las horas de este servidor desde ese día (UTC) y reinicia los desplazamientos de esos días, en una
  transacción, y la agregación las recalcula desde los logs. Se niega si falta el log de la API o de Celery de algún día (la retención de 90 días ya lo borró: perderías esas horas) salvo `--force`, y con `--force` pregunta siempre aunque pases `--yes`. Repetirlo da el mismo resultado. Límite conocido: el fichero es del día UTC en que se *escribe* la línea; una de las 23:59:59 puede caer en el del día siguiente y contarse dos veces (unas pocas líneas).
- **Cada servidor agrega sus propios logs** y escribe en la misma BD compartida con su `server` en cada fila; por eso `TELEMETRY_ENABLED` se activa **en cada servidor** (a diferencia del ETL, que solo corre en el
  primario). Hace falta `WAREHOUSE_DATABASE_URI`, pero no `WAREHOUSE_ENABLED`.

## Qué se guarda (tablas `tel_*` en `booking_dw`)

Tablas estrechas y planas (hora y etiquetas como columnas simples) para que **Grafana las lea directamente** con su fuente MariaDB. `hour` es el inicio de la hora en **UTC**. Esquema en `helpers/TelemetrySchema.py`
(la migración SQL se genera de él: `python scripts/telemetry_schema_sql.py --write`).

| Tabla | Clave | Contenido |
|---|---|---|
| `tel_http_hour` | hora, servidor, `local_id` (`-` si no hay), ruta (plantilla), método | `requests`; `status_2xx/3xx/4xx/5xx`; `duration_ms_sum`; `db_ms_sum`; `db_queries`; `response_bytes`; **histograma**: `lat_le_5`, `_10`, `_25`, `_50`, `_100`, `_250`, `_500`, `_1000`, `_2500`, `_5000`, `lat_inf` |
| `tel_booking_hour` | hora, servidor, `local_id` | `created`, `lock_waited`, `lock_wait_ms_sum`, `lock_timeouts`, `slot_conflicts` |
| `tel_task_hour` | hora, servidor, tarea | `runs`, `failures`, `retries`, `duration_ms_sum`, `duration_ms_max` |
| `tel_queue_hour` | hora, servidor, cola | `samples`, `depth_sum`, `depth_max` (colas de `TELEMETRY_QUEUES`) |
| `tel_health_hour` | hora, servidor | `samples`, `ok`, `degraded`, `error`, `critical` |
| `tel_log_offset` | servidor, fichero | `bytes_read` (hasta dónde se leyó cada log) |

**Histograma, no percentiles.** Los contadores por tramo fijo se suman entre horas, locales y servidores, y de la suma salen p50/p95/p99 (interpolando dentro del tramo; error máximo = el ancho del tramo). No se guardan
percentiles ya calculados porque no se pueden combinar. Lo que pasa de 5000 ms se informa como «>5000 ms», no se inventa un valor. Los tramos son constantes (`LATENCY_BUCKETS_MS`): cambiarlos exige migración y rompe la
comparación con las horas anteriores. Los nombres siguen a Prometheus (`requests`, `duration_ms_sum`, `lat_le_<ms>` ≈ `le`).

**Lo que no se mide (y por qué).** La *espera del pool de conexiones* de la BD: SQLAlchemy no ofrece un gancho público para medirla (solo salta el `TimeoutError` cuando se agota el pool, que acaba en un 500 y se ve
en `status_5xx` y en `http.error`); medirla exigiría sustituir la clase del pool de producción, y no se hace sin poder probarlo con la BD real. La *carga por local de las tareas de Celery*: `task.finished` no lleva
`local_id` (las tareas reciben ids de reserva o de recordatorio, no de local), así que las tareas se agregan por nombre.

## Sin datos personales

Ninguna columna ni etiqueta lleva IP, correo, teléfono, nombre, token ni `uuid`; la ruta va normalizada y `local_id` no es un dato personal. Se garantiza en cuatro sitios (con test):

1. El esquema no tiene columnas con esos nombres (`forbidden_columns()`).
2. Solo se leen campos concretos de tres tipos de evento; el resto de la línea ni se mira.
3. Las etiquetas se **validan**: la ruta debe empezar por `/` o ser `unmatched`, el método sale de una lista cerrada (si no, `OTHER`) y el `local_id` debe ser de un local que existe (el `local_id` de una petición pública
   sale del texto de la URL: un id inventado se cuenta como `-`). Quien mande peticiones con rutas o ids raros no puede llenar la tabla de etiquetas ni colar texto.
4. Un test mete IP, correos, teléfonos, nombres y tokens en todos los campos de una línea y comprueba que no aparecen en ninguna fila.

La IP sigue en el log 90 días (`docs/retention.md`), pero **no se agrega**. Las pruebas de estrés usan datos sintéticos, nunca copias de producción (#202).

## Cómo leerlo

**Informe (solo lectura):** `python scripts/telemetry_report.py [--days 30] [--server X] [--local ID] [--tz Europe/Madrid] [--json]`. Contesta:

1. **Carga por local:** peticiones, cuota del tiempo de servidor y de BD, p95 y errores 5xx.
2. **Actividad:** media de peticiones por hora de la semana (en hora local), hora punta y hora valle.
3. **Endpoints más usados** y 4. **más lentos** (por p95; solo rutas con ≥ 20 peticiones: con menos, el percentil no significa nada).
5. **Esta semana contra la anterior:** últimos 7 días frente a los 7 previos (p50, p95, media y las rutas que más cambian).
6. **Ventana de mantenimiento:** las horas de la semana (hora local) con menos peticiones por ocurrencia, penalizando las horas en que alguna cola llegó a tener mensajes o `/health` no fue `ok`.

**Cómo decidir la ventana de despliegue.** Mira el punto 6 con al menos 2–4 semanas de datos (el informe dice cuántas semanas ha observado) y **ciñe la elección al horario de cierre del salón**: el cálculo no conoce
el horario de apertura. Antes de desplegar, vuelve a mirar que las colas estén vacías y `/health` esté en `ok` (`docker/` y `docs/infrastructure.md`). Una hora con 0 peticiones de media puede ser también una hora en la que el
servicio estuvo caído: comprueba el punto 6 contra `tel_health_hour`.

**Vistas SQL** (`docs/migrations/telemetry-M2-views.sql`, solo lecturas): `v_tel_load_local_day`, `v_tel_activity_week_hour` (UTC), `v_tel_endpoint_day`, `v_tel_latency_hour` (histograma acumulado, estilo `le`),
`v_tel_queue_hour`, `v_tel_health_hour`.

**Grafana.** Fuente de datos MariaDB apuntando al esquema `booking_dw` con **un usuario de solo lectura** (`GRANT SELECT ON booking_dw.tel_* …`; no reutilices el de la API) y, mejor, a la réplica de lectura/secundario si
existe. Paneles de ejemplo (tiempo = `hour`, UTC; usa `$__timeFilter(hour)`):

```sql
-- Peticiones por hora y servidor
SELECT hour AS time, server, SUM(requests) AS requests FROM tel_http_hour WHERE $__timeFilter(hour) GROUP BY hour, server ORDER BY hour
-- Errores 5xx por ruta
SELECT hour AS time, route, SUM(status_5xx) AS errors FROM tel_http_hour WHERE $__timeFilter(hour) GROUP BY hour, route HAVING errors > 0
-- Profundidad máxima de cola
SELECT hour AS time, concat(server, '/', queue) AS metric, depth_max FROM tel_queue_hour WHERE $__timeFilter(hour)
```

Para p95 en Grafana, calcúlalo sobre `v_tel_latency_hour` (acumulado `le_*`) o usa el informe; MariaDB no tiene `histogram_quantile`.

**Preparado para Prometheus y Loki (no implementado todavía):** los nombres de columnas y etiquetas se corresponden con los de Prometheus, de modo que un `/metrics` (protegido, solo red interna) se puede generar
desde las mismas tablas sin cambiar el modelo; los logs ya son JSON con `uuid` de flujo, listos para Promtail/Loki. Endpoints `GET /api/v1/admin/telemetry/*` con token de admin: solo si hace falta, después del informe.

## Activarlo (dueño)

1. Aplicar `telemetry-M1-schema.sql` y `telemetry-M2-views.sql` (primario; después de `warehouse-M1`; son aditivas y solo crean tablas y vistas nuevas). El usuario de la API ya tiene permisos sobre `booking_dw.*`.
2. En el `.env` de **cada servidor**: `TELEMETRY_ENABLED=True` (y `WAREHOUSE_DATABASE_URI` apuntando al almacén; en el secundario, el del primario). Reiniciar `warehouse-beat` y `warehouse-worker`
   (el beat lee el calendario al arrancar). Con `TELEMETRY_ENABLED` apagado no se programa ni se ejecuta nada.
3. Ensayar: `python scripts/telemetry_aggregate.py --dry-run` (cuenta lo pendiente, no escribe). El primer paso real hace el **relleno** con los logs que existan (hasta 90 días): `TELEMETRY_MAX_BYTES_PER_RUN`
   (16 MiB; el worker del almacén tiene 768 MB y la pasada carga ese trozo en memoria) limita cada pasada y las siguientes continúan; o `python scripts/telemetry_aggregate.py` las repite hasta terminar.
4. Vigilar el evento `telemetry.aggregated` (`duration_ms`, `lines`, `skipped`, `pending`) y `telemetry.failed`. `skipped` alto = líneas que no eran JSON o no tenían la forma esperada.
5. Apagar: `TELEMETRY_ENABLED=False` y reiniciar el beat. Las tablas se pueden vaciar y reconstruir desde los logs con `--reprocess-from`.

Variables (`.env.example`): `TELEMETRY_ENABLED`, `TELEMETRY_RETENTION_DAYS` (1095), `TELEMETRY_INTERVAL_S` (300), `TELEMETRY_SAMPLE_INTERVAL_S` (60), `TELEMETRY_MAX_BYTES_PER_RUN`, `TELEMETRY_QUEUES`, `TELEMETRY_TIMEZONE` (`Europe/Madrid`).

**Límites asumidos.** Las muestras de colas y de salud van en la cola `warehouse` (`--concurrency=1`): si el ETL está en un backfill largo, se retrasan. Un servidor sin logs (contenedor nuevo, `LOG_DIR` distinto)
simplemente no aporta filas. Las líneas `http.request` de `/health` que salen bien y las `OPTIONS` se escriben a nivel `DEBUG` y por tanto no cuentan (son sondeos, no carga). Si `LOG_LEVEL` fuera `WARNING`,
no habría `http.request` que agregar: la telemetría exige nivel `INFO` en la API.

## Retención

Las tablas `tel_*` no tienen datos personales. Retención del resumen: **3 años** (`TELEMETRY_RETENTION_DAYS`, decisión del dueño del 17/12/2026), aplicada por el paso `telemetry` de la purga diaria (`docs/purge.md`; suelo de 90 días en código, entra por defecto solo con `TELEMETRY_ENABLED`). El detalle fino son los logs (90 días).
