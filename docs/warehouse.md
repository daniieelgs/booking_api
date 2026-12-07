# Almacén de datos (warehouse)

Diseño del almacén de datos para estadísticas e histórico (#221, programa #212). Es un **diseño**: el esquema y el ETL se construyen en #222 y la API en la issue de endpoints `/stats`. Cuando se implemente, este documento pasa a describir lo que existe.

Diagrama: `docs/warehouse-diagram.puml`.

## Por qué existe

- La tabla `booking` es operacional y **acotada**: se borra cada fila 12 meses después de la cita, y solo tras copiar y verificar sus hechos en el almacén (#220). No crece sin límite.
- Las estadísticas e históricos salen del almacén, nunca de `booking`. El pico de latencia del 05/12 (`private/reports/latency-spike-2026-12-05.md`) vino de decenas de `GET /booking/all` por meses, serialización N+1 y lecturas con `FOR UPDATE`.
- Una base separada por sí sola no arregla eso. Protegen el servidor: tablas resumen precalculadas, límites de rango y de filas, caché, limitación por token, pool y `max_statement_time` propios.

## Dónde vive

Otro esquema, `booking_dw`, en la **misma MariaDB** del primario (los dos servidores ya la comparten). Cuenta, pool y `max_statement_time` propios, y la URI en `WAREHOUSE_DATABASE_URI` (se lee de `globals.py`), de modo que moverlo a otro servidor o a una réplica es un cambio de configuración.

- **Mismo usuario de BD que la API (`booking`)**: se le concede acceso a `booking_dw` (`GRANT` sobre ese esquema), sin cuentas nuevas ni credenciales extra. Consecuencia asumida: la API y el ETL comparten permisos, así que la separación lectura/escritura se garantiza en el código (la API solo hace `SELECT` en `booking_dw`; solo el ETL escribe) y no con permisos de BD. Si más adelante se mueve el almacén a otro servidor o se quiere endurecer, se crean dos cuentas y solo cambia la URI.
- La API y el ETL usan **conexiones y pools distintos** al almacén, aunque el usuario sea el mismo.
- Todo cambio de esquema es **aditivo** y va en `docs/migrations/` (BD compartida por dos servidores).

## Modelo (estrella multi-negocio)

`local_id` está en todas las tablas y en la clave de todos los índices: un negocio solo ve lo suyo y los índices cubren la consulta típica.

**Hechos**

| Tabla | Grano | Contenido |
|---|---|---|
| `fact_booking` | una reserva | `booking_id` (único con `local_id`), `local_id`, `date_id`, `hour`, `service_id` (principal), `worker_id` (o miembro «sin asignar»), `status` (`C/P/D/X`), `price`, `duration_min`, `lead_minutes`, `client_ref` (NULL si no hay cliente o ya se borró), `datetime_init`, `source_updated` |
| `fact_booking_service` | reserva y servicio | desglose cuando hay varios servicios: importe y minutos por servicio |

El precio y la duración se **congelan al cerrar la reserva** (estado `D`/`X`) y se copian del catálogo vigente en ese momento; así un cambio posterior de tarifa no reescribe el histórico. No se guardan en `booking`.

**Dimensiones:** `dim_local`, `dim_service` (nombre y precio vigentes, con baja lógica), `dim_worker` (nombre, con baja lógica), `dim_date` (día, mes, año, día de semana), `dim_status` (catálogo).

**Resúmenes (lo que lee la API).** Los mantiene el ETL, no son vistas: MariaDB no materializa vistas.

| Tabla | Grano | Métricas |
|---|---|---|
| `sum_day` | local, día, trabajador | reservas activas, canceladas, ingresos, minutos reservados |
| `sum_hour` | local, día de semana, hora | reservas activas |
| `sum_service_day` | local, día, servicio | reservas, ingresos |
| `sum_status_day` | local, día, estado | reservas |
| `sum_capacity_day` | local, día, trabajador | minutos de apertura (horario menos días cerrados), para la ocupación histórica exacta |
| `sum_month_clients` | local, mes | clientes distintos y clientes recurrentes, **congelados** al cerrar el mes; el mismo cálculo se congela por año al cerrarlo |
| `sum_client_month` | local, mes, `client_ref` | reservas activas e ingresos del cliente en el mes; solo para clasificaciones («Mejores clientes»). Al borrar al cliente se borran sus filas (no afecta a los totales, que están en `sum_day`) |

Semana, mes, año y «total» se obtienen sumando días o meses, nunca recorriendo `fact_booking`. Los clientes distintos no se pueden sumar (un cliente repite entre meses), por eso se congelan por mes y por año.

### Vistas e índices

- **Vistas en el almacén:** no mejoran el rendimiento (MariaDB no las materializa). Solo se crean como interfaz estable (`v_*`) sobre los resúmenes, para poder cambiar las tablas sin tocar la API. Lo que acelera son las tablas resumen.
- **Índices en el almacén:** clave primaria o única de cada resumen empezando por `local_id` + fecha, y en `fact_booking` `(local_id, datetime_init)`, `(local_id, client_ref, datetime_init)` y la única `(local_id, booking_id)`.
- **Índices nuevos en la base transaccional** (aditivos, SQL en `docs/migrations/`; encaja con #203):
  - `booking(datetime_updated)`: el ETL lee por esa columna cada pocos minutos; sin índice sería un recorrido completo de la tabla.
  - `booking(worker_id, datetime_init)`: lo pedía el informe del pico de latencia para las lecturas operacionales de agenda; es independiente de las estadísticas.
  Todo lo demás sale del almacén y no necesita más índices operacionales. Las **vistas** (`v_*`) solo sirven de interfaz estable y de capa de permisos sobre estas tablas.

## Cómo se llena (ETL, #222)

- **Incremental por `booking.datetime_updated`** (hora local del servidor de BD, escrita por los triggers), cada pocos minutos, **incluidas las reservas futuras**: el periodo en curso también sale del almacén.
- **Idempotente**: `INSERT ... ON DUPLICATE KEY UPDATE` por `(local_id, booking_id)` y reconstrucción de los resúmenes de los días afectados.
- **Reservas borradas a mano** (`DELETE` en `booking`): reconciliación periódica que detecta los `booking_id` que ya no existen y los marca o corrige en el almacén.
- **Reservas sin trabajador** (`worker_id` NULL; había 81 en producción): el local se resuelve por el servicio; el trabajador queda como miembro «sin asignar», visible y filtrable.
- **Cierre de mes**: al terminar el mes y cuando todas sus reservas están cerradas, se congela `sum_month_clients`. Borrar después clientes inactivos no cambia el histórico.
- **Aislado como el recordatorio**: contenedor `warehouse-worker` con pool pequeño, `READ COMMITTED` y `max_statement_time`, para que no compita con la reserva (ver `docs/reminders.md`).
- **Verificación antes de borrar** (#220): una reserva solo es candidata al borrado si su fila en `fact_booking` existe y coincide en estado, importe y hora.

## Privacidad

El almacén **nunca** contiene nombre, teléfono, correo ni comentario.

- `fact_booking.client_ref` es la referencia al cliente (`client.id`). Mientras la fila de `client` exista, el hecho es un **dato seudónimo**, o sea, dato personal: consta en `docs/client-data-map.md` y lo cubren la supresión y la exportación del cliente (#223, #224).
- Al borrar al cliente (supresión o X meses sin actividad, #226) se pone `client_ref = NULL`: el hecho queda anónimo y los resúmenes no cambian.
- Los nombres de «Mejores clientes» salen de `client.name` operacional para los clientes que siguen existiendo; el resto aparece como «Cliente anonimizado».
- Consultas de un negocio sobre sus propios datos no aplican la regla k≥5; solo los agregados entre negocios (si algún día existen) la aplicarán.
- Plazos: ver `docs/retention.md` (hechos sin límite; cliente tras X meses sin actividad).

## API de estadísticas

Solo datos; el frontend dibuja. Nueva familia `/stats` (blueprint propio), con las reglas de `CLAUDE.md`: `401` sin credenciales, `403` sin permiso, `local_id` siempre del token.

- `GET /stats/dashboard?datetime_init&datetime_end&bucket=day|month&worker_id`: el cuadro de mando completo en **una** petición (lo que hoy hacen 24–39 peticiones). Con `compare=previous` devuelve también el periodo anterior.
- `POST /stats/query`: consulta flexible con **lista blanca** de métricas (`bookings`, `revenue`, `minutes`, `clients`, `cancellations`, `occupancy`), dimensiones (`day`, `month`, `weekday`, `hour`, `service`, `worker`, `status`) y filtros. Sin SQL ni campos libres.
- Roles: propietario del local (`L`) todo el local; peluquero (`W`): `403` por defecto. `worker_id` solo como filtro.
- Definiciones iguales a las de la gestión actual (ver `private/backend-necesidades-gestion.md`, apartado 5.3): activa = estado distinto de `X`; la reserva pertenece al periodo por `datetime_init`; ingresos = suma de precios de reservas activas.

### Qué cubre cada dato de la pantalla Estadísticas

| Dato en pantalla | Origen |
|---|---|
| Reservas, ingresos, ticket medio, cancelaciones | `sum_day` (ticket = ingresos / reservas) |
| Clientes distintos | `sum_month_clients` (meses cerrados) y `fact_booking` acotado al mes en curso |
| Ocupación | minutos reservados de `sum_day` entre minutos de `sum_capacity_day` |
| Comparación con el periodo anterior | mismo cálculo sobre el rango previo (`compare=previous`) |
| Evolución por día o mes | `sum_day` agrupado |
| Servicios más reservados | `sum_service_day` |
| Por peluquero | `sum_day` por trabajador |
| Estados | `sum_status_day` |
| Días de la semana y horas | `sum_day` por día de semana y `sum_hour` |
| Mejores clientes (con nombre) | `sum_client_month` (los 8 primeros del periodo) + nombre en `client` (ver abajo) |
| Mejor día | `sum_day` máximo del periodo |
| Reservas por día trabajado | reservas / días con reservas |
| Duración media | `sum_day` minutos / reservas |
| Antelación media | `fact_booking.lead_minutes` |
| % de clientes recurrentes | `sum_month_clients` |

Más allá de la pantalla actual, el modelo permite: tasa de cancelación por servicio o peluquero, ocupación por trabajador, retención de clientes, ingresos por hora punta y evolución interanual.

### Cómo salen los «Mejores clientes» sin datos personales en el almacén

1. La API pide al almacén los 8 `client_ref` con más reservas (a igualdad, más ingresos) del periodo, sumando `sum_client_month`: pocas filas por cliente y mes, con índice `(local_id, mes)`.
2. Con esos 8 ids hace **una** consulta a la base operacional: `SELECT id, name FROM client WHERE id IN (...) AND local_id = ?` (clave primaria, 8 filas).
3. Une los resultados en la aplicación. Si el cliente ya no existe, se muestra «Cliente anonimizado» (en la práctica no aparece, porque se borran sus filas de `sum_client_month`).

Son dos consultas pequeñas y no un `JOIN` entre esquemas: así el almacén sigue siendo movible a otro servidor. Se cachea con el resto del dashboard.

### Límites que impone no guardar los datos del cliente

- **Clientes borrados:** sus reservas siguen contando en reservas, ingresos y demás totales, pero dejan de aparecer en «Mejores clientes» y en los clientes distintos de rangos libres (se calculan con la referencia que queda). Los meses y años ya cerrados no cambian porque están congelados.
- **Clientes distintos y recurrentes en rangos libres** (por ejemplo, del 10 al 25): se calculan sobre `fact_booking`, acotado por rango máximo, y pueden quedarse cortos en los clientes ya borrados. Los periodos naturales (mes y año cerrados) son exactos.
- **Sin historial por persona:** no hay ficha de un cliente ni búsqueda por nombre o teléfono en el almacén; eso es operacional y solo cubre los últimos 12 meses.
- **Reservas sin cliente** (sin `client_id`) cuentan en todo, salvo en clientes distintos y mejores clientes.
- **Nombre:** es el más reciente de `client.name`, no el de cada reserva.
- **Cohortes y retención de largo plazo** (por ejemplo, cuántos clientes de 2026 vuelven en 2028) quedan limitadas a lo que el cliente conserve activo: más allá de X meses sin actividad no hay identidad con la que enlazar. Sí se pueden hacer con clientes activos.

Todo lo que muestra hoy la pantalla Estadísticas se puede dar con estas limitaciones.

### Velocidad esperada

Todo el dashboard sale de resúmenes (decenas o pocos cientos de filas por petición) y del caché. Los dos puntos más caros son los clientes distintos de un rango libre y los mejores clientes de un periodo largo; por eso existen los congelados y `sum_client_month`. Es una estimación de diseño, no una medición: #222 debe medir con un volumen sintético (por ejemplo, 5 años de un negocio con varios miles de reservas al año) antes de dar el diseño por válido.

## Protección del servidor

| Medida | Efecto |
|---|---|
| Resúmenes precalculados | La API lee decenas de filas, no miles |
| Rango máximo y tope de filas por petición | Ninguna consulta recorre años en bruto |
| Caché en Redis, clave con la versión del almacén que sube el ETL | Peticiones repetidas gratis y sin datos viejos |
| *Single-flight* | Cien peticiones iguales a la vez calculan una |
| Límite por token (#204) | Un frontend con bucle no satura la API |
| Pool y `max_statement_time` propios | Una consulta lenta no agota la conexión de las reservas |

## Decisiones abiertas

- **Rangos máximos** y tamaño de caché: se fijan con datos reales en #222.
- **Histórico del backoffice de más de 12 meses**: confirmar con el dueño que le basta con las estadísticas (las reservas individuales de más de 12 meses ya no existirán).
- **X meses de inactividad** y que la reserva no es documento contable: validación del asesor (#214).
