# Almacén de datos (warehouse)

Diseño del almacén de datos para estadísticas e histórico (#221, programa #212). Es un **diseño**: el esquema y el ETL se construyen en #222 y la API en la issue de endpoints `/stats`. Cuando se implemente, este documento pasa a describir lo que existe.

Diagrama: `docs/warehouse-diagram.puml`.

## Por qué existe

- La tabla `booking` es operacional y **acotada**: se borra cada fila 12 meses después de la cita, y solo tras copiar y verificar sus hechos en el almacén (#220). No crece sin límite.
- Las estadísticas e históricos salen del almacén, nunca de `booking`. El pico de latencia del 05/12 (`private/reports/latency-spike-2026-12-05.md`) vino de decenas de `GET /booking/all` por meses, serialización N+1 y lecturas con `FOR UPDATE`.
- Una base separada por sí sola no arregla eso. Protegen el servidor: tablas resumen precalculadas, límites de rango y de filas, caché, limitación por token, pool y `max_statement_time` propios.

## Dónde vive

Otro esquema, `booking_dw`, en la **misma MariaDB** del primario (los dos servidores ya la comparten). Cuenta, pool y `max_statement_time` propios, y la URI en `WAREHOUSE_DATABASE_URI` (se lee de `globals.py`), de modo que moverlo a otro servidor o a una réplica es un cambio de configuración.

- Cuenta de escritura (solo el ETL): `INSERT/UPDATE/DELETE` sobre `booking_dw` y `SELECT` sobre las tablas operacionales que lee.
- Cuenta de lectura (la API): solo `SELECT` sobre `booking_dw`, nada del esquema operacional.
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
| `sum_month_clients` | local, mes | clientes distintos y clientes recurrentes, **congelados** al cerrar el mes |

Semana, mes, año y «total» se obtienen sumando días o meses, nunca recorriendo `fact_booking`. Las **vistas** (`v_*`) solo sirven de interfaz estable y de capa de permisos sobre estas tablas.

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
| Mejores clientes (con nombre) | `fact_booking` por `client_ref` del periodo + nombre de `client` |
| Mejor día | `sum_day` máximo del periodo |
| Reservas por día trabajado | reservas / días con reservas |
| Duración media | `sum_day` minutos / reservas |
| Antelación media | `fact_booking.lead_minutes` |
| % de clientes recurrentes | `sum_month_clients` |

Más allá de la pantalla actual, el modelo permite: tasa de cancelación por servicio o peluquero, ocupación por trabajador, retención de clientes, ingresos por hora punta y evolución interanual.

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
