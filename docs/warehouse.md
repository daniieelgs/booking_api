# Almacén de datos (warehouse)

Diseño del almacén de datos para estadísticas e histórico (#221, programa #212). El esquema y el ETL están implementados en #222 (`helpers/WarehouseSchema.py`, `helpers/WarehouseEtl.py`); la API `/stats` es #246. La sección «Implementación y operación» dice qué existe y en qué se aparta del diseño inicial.

Diagrama: `docs/warehouse-diagram.puml`.

## Decisiones del titular (07/12)

- La reserva (`booking`) se borra de la base operacional **18 meses** después de la cita (configurable por local), solo tras copiar y verificar sus hechos en el almacén (#220).
- La ficha del cliente (`client`) se **borra** de la base operacional tras **24 meses sin actividad** (#226) y sus estadísticas siguen en el almacén. Una reserva futura cuenta como actividad.
- Derecho de acceso: tras autenticar al cliente se le envían todos sus datos de la base operacional **y del almacén** (#223).
- Derecho de supresión: se cancelan sus reservas futuras, se borran sus reservas operacionales (sus hechos ya están en el almacén) y se borra su ficha (#224).
- La base operacional tiene que ser ágil para el día a día: consultar reservas y huecos, registrar reservas y algunas estadísticas en tiempo real. Todo lo histórico va al almacén.

## Por qué existe

- `booking` es operacional y **acotada**: 18 meses de reservas y no crece sin límite.
- Las estadísticas históricas salen del almacén, no de `booking`. El pico de latencia del 05/12 (`private/reports/latency-spike-2026-12-05.md`) vino de decenas de `GET /booking/all` por meses, serialización N+1 y lecturas con `FOR UPDATE`.
- Una base separada por sí sola no lo arregla. Protegen el servidor las tablas resumen precalculadas, los límites de rango y de filas, la caché, la limitación por token, y el pool y `max_statement_time` propios.

## Qué se queda en la base operacional

Lo que necesita respuesta inmediata y trabaja sobre pocas filas: agenda y reservas de un rango corto, huecos libres, registrar o cancelar una reserva y los contadores «de hoy» o «de la semana» (índice `(worker_id, datetime_init)`, rango acotado). Un rango largo ya no se sirve desde `booking`: lo devuelve el almacén. La API usa el operacional para estadísticas solo cuando el rango cabe en pocos días.

## Dónde vive

Otro esquema, `booking_dw`, en la **misma MariaDB** del primario (los dos servidores ya la comparten). La URI está en `WAREHOUSE_DATABASE_URI` (se lee de `globals.py`), de modo que moverlo a otro servidor o a una réplica es un cambio de configuración.

- **Mismo usuario de BD que la API (`booking`)**: se le concede acceso a `booking_dw` (`GRANT` sobre ese esquema), sin cuentas nuevas. Consecuencia asumida: la API y el ETL comparten permisos, así que la separación lectura/escritura se garantiza en el código (la API solo hace `SELECT` en `booking_dw`; solo el ETL escribe) y no con permisos de BD. Si se endurece, se crean dos cuentas y solo cambia la URI.
- La API y el ETL usan **conexiones y pools distintos** al almacén.
- Todo cambio de esquema es **aditivo** y va en `docs/migrations/` (BD compartida por dos servidores).

## Modelo (estrella multi-negocio)

`local_id` está en todas las tablas y en la clave de todos los índices: un negocio solo ve lo suyo.

**Hechos**

| Tabla | Grano | Contenido |
|---|---|---|
| `fact_booking` | una reserva | `booking_id` (único con `local_id`), `local_id`, `date_id`, `hour`, `worker_id` (o «sin asignar»), `status` (`C/P/D/X/N`), `origin` (`W/S/O/A`, #248), `price`, `duration_min`, `lead_minutes`, `reminder_consent` (aceptó, no aceptó, sin dato), `client_ref`, `is_first_booking`, `datetime_init`, `source_updated` |
| `fact_booking_service` | reserva y servicio | importe y minutos por servicio; de aquí salen los servicios que se reservan juntos |
| `fact_reminder` | un recordatorio | `local_id`, `booking_id`, fecha, canal, estado (enviado, fallido, baja…) |

El precio de cada servicio es el que guarda la línea de la reserva (`service_booking.price`, el del momento de reservar, #340); `dim_service` lleva el vigente. El precio y la duración del hecho se **congelan al cerrar la reserva** (estado `D`/`X`/`N`): un cambio posterior no reescribe el histórico. Si el ETL copió un precio nuevo antes de existir la columna, `scripts/fix_frozen_prices.py --since <instante UTC del cambio> --dry-run` lo muestra y sin `--dry-run` lo corrige. La casilla de recordatorios se copia a `fact_booking` porque `reminder_consent` se borra con su reserva.

**Dimensiones:** `dim_service` y `dim_worker` (nombre y precio vigentes; el nombre del trabajador es del empleado, no del cliente) y `dim_client` (`client_ref`, primera y última reserva activa, **sin** nombre ni teléfono). El local, la fecha y el estado no necesitan tabla propia: `local_id` va en todas las filas, el día, la hora y el día de la semana se guardan en el hecho y el estado es una letra.

**Resúmenes** (lo que lee la API; los mantiene el ETL, no son vistas porque MariaDB no las materializa). Casi todos tienen **grano día**: el ETL reconstruye los días afectados por cada lote, lo que lo hace idempotente, y la API agrupa por semana, mes o año al leer (cientos de filas por local y año, no miles). `worker_id = 0` es «sin asignar».

| Tabla | Grano | Métricas |
|---|---|---|
| `sum_day` | local, día, trabajador | reservas activas, canceladas, ingresos, minutos reservados (las ausentes, estado `N`, no son activas ni ingreso: cuentan solo en `sum_status_day` y `fact_booking`, de donde sale el ingreso perdido) |
| `sum_hour` | local, día, hora | reservas activas y minutos (valles y picos; el día de la semana va en la fila) |
| `sum_service_day` | local, día, servicio | reservas, ingresos, minutos |
| `sum_worker_service_day` | local, día, trabajador, servicio | reservas, ingresos (especialidad de cada empleado) |
| `sum_service_pair_day` | local, día, servicio A, servicio B | veces reservados juntos |
| `sum_status_day` | local, día, estado | reservas |
| `sum_capacity_day` | local, día, trabajador | minutos de apertura (horario menos días cerrados), para la ocupación exacta |
| `sum_reminder_day` | local, día, canal, estado | recordatorios |
| `sum_consent_day` | local, día, consentimiento | reservas con casilla aceptada, no aceptada o sin dato |
| `sum_origin_day` | local, día, origen | reservas activas e ingresos según quién creó la reserva: `W` web, `S` peluquero, `O` dueña, `A` administrador (#248). El peluquero concreto **no** se copia al almacén |
| `sum_client_month` | local, mes, `client_ref` | reservas e ingresos del cliente; para «Mejores clientes» |
| `sum_period_clients` | local, mes o año | clientes distintos, nuevos y recurrentes, **congelados** al cerrar el periodo |

El origen de la reserva (#248) y las ausentes (#249, estado `N`) ya se resumen: ver `sum_origin_day` y `sum_status_day`.

Semana, mes, año y «total» se obtienen sumando días o meses, nunca recorriendo `fact_booking`. Los clientes distintos no se suman (un cliente repite entre meses), por eso se congelan por mes y año.

### Vistas e índices

- **Vistas en el almacén:** no aceleran nada. Solo sirven de interfaz estable (`v_*`) sobre los resúmenes, para cambiar las tablas sin tocar la API.
- **Índices en el almacén:** clave de cada resumen empezando por `local_id` y fecha, y en `fact_booking` `(local_id, datetime_init)`, `(local_id, client_ref, datetime_init)` y la única `(local_id, booking_id)`.
- **Índices nuevos en la base operacional** (aditivos, SQL en `docs/migrations/`; encaja con #203): `booking(datetime_updated)` (el ETL lee por esa columna cada pocos minutos; sin índice recorrería toda la tabla) y `booking(worker_id, datetime_init)` (lecturas de agenda; lo pedía el informe del pico de latencia).

## Cómo se llena (ETL, #222)

- **Incremental por `booking.datetime_updated`** (hora local del servidor de BD, escrita por los triggers), cada pocos minutos y **con las reservas futuras**: el periodo en curso también sale del almacén.
- **Idempotente**: `INSERT ... ON DUPLICATE KEY UPDATE` por `(local_id, booking_id)` y reconstrucción de los resúmenes de los días afectados. También lee `reminder` y `reminder_consent`.
- **Reservas borradas a mano** (`DELETE` en `booking`): reconciliación periódica que detecta los `booking_id` que ya no existen y los corrige en el almacén.
- **Reservas sin trabajador** (`worker_id` NULL; había 81 en producción): el local se resuelve por el servicio; el trabajador queda como «sin asignar», visible y filtrable.
- **Cierre de mes y de año**: cuando todas las reservas del periodo están cerradas, se congelan los clientes distintos, nuevos, recurrentes y perdidos. Borrar clientes después no cambia el histórico.
- **Aislado como el recordatorio**: contenedor `warehouse-worker` con pool pequeño, `READ COMMITTED` y `max_statement_time` (ver `docs/reminders.md`).
- **Verificación antes de borrar** (#220): una reserva solo es candidata si su fila en `fact_booking` existe y coincide en estado, importe y hora. Con 18 meses de margen, el ETL va muy por delante del borrado.

## Implementación y operación (#222)

**Qué hay.** Esquema en SQLAlchemy Core (`helpers/WarehouseSchema.py`) y su SQL versionado (`docs/migrations/warehouse-M1-schema.sql`, generado con `scripts/warehouse_schema_sql.py`; un test comprueba que no divergen). ETL en `helpers/WarehouseEtl.py`, tarea `warehouse_etl` en la cola `warehouse`, worker y beat propios en los dos `docker-compose` (`warehouse-worker`, `warehouse-beat`, `make_celery_warehouse.py`). Un test recorre el esquema y falla si una columna parece un dato personal del cliente, y otro comprueba que ningún valor personal llega al almacén.

**Cómo funciona.**
- Marca de avance `(datetime_updated, id)` en `etl_state`; cada ejecución reprocesa `WAREHOUSE_OVERLAP_MINUTES` (10) por detrás para no perder una transacción que confirmó tarde. Todo es `upsert` por `(local_id, booking_id)`.
- **Backfill** la primera vez (sin marca): recorre `booking` por `id`, en lotes de `WAREHOUSE_BATCH`, y continúa donde se quedó si se corta. Al terminar, la marca incremental queda en el máximo de `datetime_updated` visto antes de empezar.
- Un lote = una transacción en el almacén (hechos, resúmenes y marca juntos): si falla, no queda a medias. Solo se hace `SELECT` en la base operacional, con `max_statement_time`, y hay una pausa entre lotes.
- **Capacidad:** se calcula con el horario y los trabajadores **actuales** (no hay histórico de horarios); se refresca de hace 7 días a 60 por delante y los días anteriores quedan como se calcularon. El primer ETL la rellena desde la primera reserva.
- **Congelado:** un mes o año se congela cuando terminó hace más de 7 días y no se vuelve a tocar.
- **Borrados a mano:** dentro de `WAREHOUSE_RECONCILE_DAYS` (30) una reserva que ya no existe en `booking` se marca cancelada (`source_deleted`). Fuera de esa ventana no se toca: ahí desaparece por la retención (#220) y su hecho **debe** quedarse.
- **#220** usa `verified_booking_ids(...)`: solo se borra una reserva cuyo hecho esté copiado con el mismo estado y hora.

**Activarlo (dueño, primero en el secundario, fuera del horario de apertura).**
1. Aplicar `warehouse-M1-schema.sql` (cuenta con DDL) y `warehouse-M2-booking-indexes.sql` en el primario; dar al usuario de la API `GRANT SELECT, INSERT, UPDATE, DELETE ON booking_dw.*` (sin contraseñas en ningún sitio).
2. `WAREHOUSE_DATABASE_URI` (esquema `booking_dw`) y `WAREHOUSE_ENABLED=True`; reiniciar el beat. Con ambos apagados no se programa nada.
3. Ensayar antes con `run_etl(dry_run=True)`: cuenta lo pendiente y no escribe.
4. Vigilar el evento `warehouse.done` (`duration_ms`, `bookings`, `batches`) y `warehouse.failed`; la primera ejecución es el backfill y puede necesitar varias pasadas.
5. **Servidor que solo lee (el secundario):** `WAREHOUSE_DATABASE_URI` apuntando al almacén del primario (mismo host y puerto que su `DATABASE_URI`, esquema `booking_dw`) y `WAREHOUSE_ENABLED=False`; así sirve `/stats` sin ejecutar un segundo ETL. Reiniciar `web`.
6. Apagar: `WAREHOUSE_ENABLED=False` y reiniciar el beat. El almacén se puede borrar entero y reconstruir con el backfill.

**Aún no hecho (otras issues).** La API `/stats` (#246); medir con volumen sintético (5 años) antes de fijar los rangos máximos; las entradas del mapa de datos para las tablas con `client_ref` y la exportación de lo del almacén (#223); y medir con volumen sintético. El ETL **sí** está probado contra MariaDB 10.5.19 real (`tests/integration/services/test_warehouse_mariadb.py`): migración M1 aplicada dos veces, `ON DUPLICATE KEY UPDATE`, triggers reales, dos ETL a la vez, `max_statement_time`, `READ COMMITTED` y uso del índice nuevo. Con volumen real y el servidor de producción aún no.

## Privacidad

El almacén **nunca** contiene nombre, teléfono, correo ni comentario.

- `client_ref` es `client.id`. Mientras la ficha tenga teléfono, es un **dato seudónimo**, o sea, dato personal: consta en `docs/client-data-map.md` y lo cubren la exportación y la supresión.
- **Al borrar la ficha** (inactividad o petición) desaparece su teléfono y su nombre. La referencia sigue en el almacén, pero ya no lleva a nadie: no existe ninguna tabla que la una con una persona (los ids no se reutilizan). Por eso sirven la retención y los clientes perdidos, y por eso los hechos no se tocan.
- **Validar con el asesor (#214):** que un número con historial y sin ficha detrás se considera anónimo. Si no, la alternativa es poner la referencia a NULL al borrar la ficha (conmutador en configuración); se pierde la retención de esos clientes, y los meses y años ya cerrados no cambian porque están congelados.
- **Nombres en «Mejores clientes»:** `client` no guarda nombre; vienen de `booking.client_name` de la última reserva de cada cliente (lectura operacional de 8 ids como máximo, solo si se pide la sección); sin reservas ya borradas por retención sale «Cliente anonimizado».
- **Exportación (#223):** tras autenticar al cliente, se entrega lo de la base operacional (su reserva, ficha, casilla de recordatorios) y lo del almacén que lleve su `client_ref` (`fact_booking`, `fact_booking_service`, `fact_reminder` y sus filas de `sum_client_month`).
- **Supresión (#224):** 1) se cancelan sus reservas futuras y se esperan los correos de cancelación, que necesitan sus datos de contacto; 2) se comprueba que el ETL copió todas sus reservas; 3) se borran sus reservas operacionales; 4) se borra su ficha. Sus estadísticas quedan en el almacén.
- Las consultas de un negocio sobre sus propios datos no aplican k≥5; solo lo harían los agregados entre negocios, si algún día existen.
- Plazos: `docs/retention.md`.

## API de estadísticas

Contrato detallado (parámetros, respuesta, límites, permisos): `docs/stats-api.md`. Solo datos; el frontend dibuja. Familia `/stats` (blueprint propio) con las reglas de `CLAUDE.md`: `401` sin credenciales, `403` sin permiso, `local_id` siempre del token.

- `GET /stats/dashboard?datetime_init&datetime_end&bucket=day|month&worker_id&compare=previous`: el cuadro de mando completo en **una** petición (hoy son 24–39).
- `POST /stats/query`: consulta flexible con **lista blanca** de métricas, dimensiones y filtros. Sin SQL ni campos libres.
- Roles: propietario (`L`) todo el local; peluquero (`W`): `403` por defecto. `worker_id` solo filtra.
- Definiciones iguales a las de la gestión actual (`private/backend-necesidades-gestion.md`, 5.3): activa = estado distinto de `X`; la reserva pertenece al periodo por `datetime_init`; ingresos = suma de precios de las activas.

### Pantalla actual de Estadísticas

| Dato en pantalla | Origen |
|---|---|
| Reservas, ingresos, ticket medio, cancelaciones | `sum_day` (ticket = ingresos / reservas) |
| Clientes distintos | `sum_period_clients` (meses y años cerrados) y `fact_booking` acotado al mes en curso |
| Ocupación | minutos reservados de `sum_day` entre minutos de `sum_capacity_day` |
| Comparación con el periodo anterior | mismo cálculo sobre el rango previo |
| Evolución por día o mes | `sum_day` agrupado |
| Servicios más reservados | `sum_service_day` |
| Por peluquero | `sum_day` por trabajador |
| Estados | `sum_status_day` |
| Días de la semana y horas | `sum_day` por día de semana y `sum_hour` |
| Mejores clientes (con nombre) | `sum_client_month` (los 8 primeros) + nombre en `client` |
| Mejor día, reservas por día trabajado, duración media | `sum_day` |
| Antelación media | `fact_booking.lead_minutes` |
| % de clientes recurrentes | `sum_period_clients` |

**Mejores clientes sin datos personales en el almacén:** la API pide al almacén los 8 `client_ref` con más reservas del periodo (a igualdad, más ingresos) y con esos ids hace **una** consulta a `client` (`WHERE id IN (...) AND local_id = ?`, clave primaria). Une en la aplicación. Son dos consultas pequeñas y no un `JOIN` entre esquemas, para poder mover el almacén.

### Estadísticas nuevas pedidas

| Pregunta | Origen | Estado |
|---|---|---|
| Horas valle y picos (ofertas, refuerzo de personal) | `sum_hour`: reservas y ocupación por día de semana y hora | Se puede ya |
| Servicios más rentables | `sum_service_day`: ingresos por minuto y por reserva | Se puede ya |
| Qué servicios se reservan juntos | `sum_service_pair_day` | Se puede ya |
| Productividad, ocupación y especialidad por empleado | `sum_day` + `sum_capacity_day` por trabajador; `sum_worker_service_month` | Se puede ya |
| Ingresos y reservas mes a mes, clientes nuevos y frecuentes | `sum_day`, `sum_period_clients` | Se puede ya |
| Retención y clientes que dejan de venir | `sum_period_clients` (perdidos) y `dim_client` | Se puede ya (ver validación del asesor) |
| Recordatorios por canal y cuántos clientes aceptan | `sum_reminder_day`, `fact_booking.reminder_consent` | Se puede ya |
| Canal que mejor convierte | `sum_origin_month`: reservas por origen | **Falta el dato**: `booking.server_name` es el servidor, no el canal. Hay que registrar el origen de cada reserva (web, backoffice, enlace…). La **conversión** (visitas a reservas) exige el tráfico de la web, que no está en este sistema: se pueden dar reservas e ingresos por origen, no la conversión |
| Impacto económico de las ausencias; si conviene pedir señal o recordatorios | `sum_day` (no presentadas, ingresos perdidos); comparar la tasa de ausencias con y sin recordatorio aceptado | **Falta el dato**: no existe un estado «no presentado» (hoy `D` = hecha). Hay que añadirlo y que el backoffice lo marque. La señal no se puede evaluar con datos propios hasta que exista |
| Servicios que impulsan la venta cruzada de **productos** | — | **No es posible**: el sistema no tiene productos ni ventas. Solo servicios reservados juntos |

Las dos faltas se resuelven con trabajo nuevo y aditivo: una columna `origin` en `booking` y un estado `N`. Se abren como issues propias porque tocan el esquema operacional y el frontend; las estadísticas correspondientes empiezan a acumular datos desde que se activen.

## Límites de no guardar los datos del cliente

- **Sin historial por persona:** no hay ficha ni búsqueda por nombre o teléfono en el almacén; eso es operacional.
- **Reservas sin cliente** (sin `client_id`) cuentan en todo menos en clientes distintos, nuevos y recurrentes.
- **Nombre:** el de la reserva más reciente del cliente (`booking.client_name`), no el de cada reserva.
- **Rangos libres** de clientes distintos (por ejemplo del 10 al 25) se calculan sobre `fact_booking` acotado; los meses y años cerrados son exactos porque están congelados.

## Protección del servidor

| Medida | Efecto |
|---|---|
| Resúmenes precalculados | La API lee decenas de filas, no miles |
| Rango máximo y tope de filas por petición | Ninguna consulta recorre años en bruto |
| Caché en Redis, clave con la versión del almacén que sube el ETL | Peticiones repetidas gratis y sin datos viejos |
| *Single-flight* | Cien peticiones iguales a la vez calculan una |
| Límite por token (#204) | Un frontend con bucle no satura la API |
| Pool y `max_statement_time` propios | Una consulta lenta no agota la conexión de las reservas |

### Velocidad esperada

Todo el dashboard sale de resúmenes y de la caché. Lo más caro son los clientes distintos de un rango libre y los mejores clientes de un periodo largo; por eso existen los valores congelados y `sum_client_month`. Es una estimación de diseño, no una medición: #222 debe medir con un volumen sintético (por ejemplo, 5 años de un negocio con varios miles de reservas al año) antes de dar el diseño por válido.

## Decisiones abiertas

- **Asesor (#214):** que la referencia sin ficha es anónima; los 24 meses de inactividad; que la reserva no es documento contable.
- **Histórico del backoffice de más de 18 meses:** confirmar con el dueño que le basta con las estadísticas.
- **Origen y «no presentado»:** aprobar las dos columnas nuevas y cómo las rellena el frontend.
- **Rangos máximos** y tamaño de caché: se fijan con datos reales en #222.
