-- M2 · Telemetría técnica (#225): vistas `v_tel_*` sobre las tablas `tel_*` (las preguntas del issue, listas para Grafana o para un `SELECT`).
-- MariaDB 10.5. Idempotente (CREATE OR REPLACE) y aditiva: son solo lecturas, no cambian datos. Requiere `telemetry-M1-schema.sql`.
-- OJO: las horas son UTC (los logs van en UTC). `weekday`/`hour_of_day` de estas vistas también son UTC: para «hora del salón» usa
-- `scripts/telemetry_report.py` (que convierte a TELEMETRY_TIMEZONE) o `CONVERT_TZ(hour, 'UTC', 'Europe/Madrid')` en la consulta de Grafana
-- (necesita las tablas de zonas horarias de MariaDB cargadas). Sin datos personales: ninguna columna lleva IP, correo, teléfono ni nombres.

USE booking_dw;

-- Carga por local y día: ¿qué local consume más?
CREATE OR REPLACE VIEW v_tel_load_local_day AS
SELECT DATE(hour) AS day, server, local_id,
       SUM(requests) AS requests, SUM(status_5xx) AS errors_5xx,
       SUM(duration_ms_sum) AS duration_ms_sum, SUM(db_ms_sum) AS db_ms_sum, SUM(db_queries) AS db_queries, SUM(response_bytes) AS response_bytes
FROM tel_http_hour
GROUP BY DATE(hour), server, local_id;

-- Actividad por día de la semana (0 = lunes) y hora del día, en UTC: ¿a qué horas está más activo el servidor?
CREATE OR REPLACE VIEW v_tel_activity_week_hour AS
SELECT WEEKDAY(hour) AS weekday, HOUR(hour) AS hour_of_day, server,
       SUM(requests) AS requests, COUNT(DISTINCT DATE(hour)) AS days_observed
FROM tel_http_hour
GROUP BY WEEKDAY(hour), HOUR(hour), server;

-- Endpoints por día: ¿cuáles se usan más y cuánto tardan de media? (el p95 sale de `v_tel_latency_hour` o del informe)
CREATE OR REPLACE VIEW v_tel_endpoint_day AS
SELECT DATE(hour) AS day, route, method,
       SUM(requests) AS requests, SUM(status_4xx) AS errors_4xx, SUM(status_5xx) AS errors_5xx,
       SUM(duration_ms_sum) / SUM(requests) AS avg_ms, SUM(db_ms_sum) / SUM(requests) AS avg_db_ms, SUM(db_queries) * 1.0 / SUM(requests) AS avg_db_queries
FROM tel_http_hour
GROUP BY DATE(hour), route, method;

-- Histograma de latencia acumulado por hora y servidor (tramos «menor o igual», como `le` de Prometheus): de aquí salen p50/p95/p99.
CREATE OR REPLACE VIEW v_tel_latency_hour AS
SELECT hour, server, SUM(requests) AS requests,
       SUM(lat_le_5) AS le_5,
       SUM(lat_le_5 + lat_le_10) AS le_10,
       SUM(lat_le_5 + lat_le_10 + lat_le_25) AS le_25,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50) AS le_50,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100) AS le_100,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100 + lat_le_250) AS le_250,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100 + lat_le_250 + lat_le_500) AS le_500,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100 + lat_le_250 + lat_le_500 + lat_le_1000) AS le_1000,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100 + lat_le_250 + lat_le_500 + lat_le_1000 + lat_le_2500) AS le_2500,
       SUM(lat_le_5 + lat_le_10 + lat_le_25 + lat_le_50 + lat_le_100 + lat_le_250 + lat_le_500 + lat_le_1000 + lat_le_2500 + lat_le_5000) AS le_5000
FROM tel_http_hour
GROUP BY hour, server;

-- Colas: profundidad media y máxima por hora (muestreada cada minuto).
CREATE OR REPLACE VIEW v_tel_queue_hour AS
SELECT hour, server, queue, samples, depth_sum * 1.0 / samples AS depth_avg, depth_max
FROM tel_queue_hour;

-- /health: proporción de muestras en `ok` por hora (para decidir ventanas de mantenimiento y vigilar caídas).
CREATE OR REPLACE VIEW v_tel_health_hour AS
SELECT hour, server, samples, ok * 1.0 / samples AS ok_ratio, degraded, error, critical
FROM tel_health_hour;

-- Reversión: DROP VIEW v_tel_load_local_day, v_tel_activity_week_hour, v_tel_endpoint_day, v_tel_latency_hour, v_tel_queue_hour, v_tel_health_hour;
