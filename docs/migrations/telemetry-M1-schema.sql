-- M1 · Telemetría técnica (#225): tablas `tel_*` en el esquema `booking_dw` (el del almacén). GENERADO por scripts/telemetry_schema_sql.py: no se edita a mano.
-- MariaDB 10.5. Idempotente (IF NOT EXISTS). Aditivo: el código antiguo del otro servidor lo ignora. Requiere `warehouse-M1-schema.sql` aplicado (crea el esquema).
-- Sin datos personales: ni IP, ni correo, ni teléfono, ni nombres, ni tokens (docs/telemetry.md). El usuario de la API ya tiene permisos sobre `booking_dw.*`.

USE booking_dw;


CREATE TABLE IF NOT EXISTS tel_booking_hour (
	hour DATETIME NOT NULL,
	server VARCHAR(40) NOT NULL,
	local_id VARCHAR(32) NOT NULL,
	created BIGINT NOT NULL,
	lock_waited BIGINT NOT NULL,
	lock_wait_ms_sum FLOAT NOT NULL,
	lock_timeouts BIGINT NOT NULL,
	slot_conflicts BIGINT NOT NULL,
	PRIMARY KEY (hour, server, local_id)
);
CREATE INDEX IF NOT EXISTS ix_tel_booking_local ON tel_booking_hour (local_id, hour);

CREATE TABLE IF NOT EXISTS tel_health_hour (
	hour DATETIME NOT NULL,
	server VARCHAR(40) NOT NULL,
	samples BIGINT NOT NULL,
	ok BIGINT NOT NULL,
	degraded BIGINT NOT NULL,
	error BIGINT NOT NULL,
	critical BIGINT NOT NULL,
	PRIMARY KEY (hour, server)
);

CREATE TABLE IF NOT EXISTS tel_http_hour (
	hour DATETIME NOT NULL,
	server VARCHAR(40) NOT NULL,
	local_id VARCHAR(32) NOT NULL,
	route VARCHAR(120) NOT NULL,
	method VARCHAR(8) NOT NULL,
	requests BIGINT NOT NULL,
	status_2xx BIGINT NOT NULL,
	status_3xx BIGINT NOT NULL,
	status_4xx BIGINT NOT NULL,
	status_5xx BIGINT NOT NULL,
	duration_ms_sum FLOAT NOT NULL,
	db_ms_sum FLOAT NOT NULL,
	db_queries BIGINT NOT NULL,
	response_bytes BIGINT NOT NULL,
	lat_le_5 BIGINT NOT NULL,
	lat_le_10 BIGINT NOT NULL,
	lat_le_25 BIGINT NOT NULL,
	lat_le_50 BIGINT NOT NULL,
	lat_le_100 BIGINT NOT NULL,
	lat_le_250 BIGINT NOT NULL,
	lat_le_500 BIGINT NOT NULL,
	lat_le_1000 BIGINT NOT NULL,
	lat_le_2500 BIGINT NOT NULL,
	lat_le_5000 BIGINT NOT NULL,
	lat_inf BIGINT NOT NULL,
	PRIMARY KEY (hour, server, local_id, route, method)
);
CREATE INDEX IF NOT EXISTS ix_tel_http_local ON tel_http_hour (local_id, hour);
CREATE INDEX IF NOT EXISTS ix_tel_http_route ON tel_http_hour (route, hour);

CREATE TABLE IF NOT EXISTS tel_log_offset (
	server VARCHAR(40) NOT NULL,
	log_file VARCHAR(80) NOT NULL,
	bytes_read BIGINT NOT NULL,
	datetime_updated DATETIME NOT NULL,
	PRIMARY KEY (server, log_file)
);

CREATE TABLE IF NOT EXISTS tel_queue_hour (
	hour DATETIME NOT NULL,
	server VARCHAR(40) NOT NULL,
	queue VARCHAR(40) NOT NULL,
	samples BIGINT NOT NULL,
	depth_sum BIGINT NOT NULL,
	depth_max BIGINT NOT NULL,
	PRIMARY KEY (hour, server, queue)
);

CREATE TABLE IF NOT EXISTS tel_task_hour (
	hour DATETIME NOT NULL,
	server VARCHAR(40) NOT NULL,
	task VARCHAR(120) NOT NULL,
	runs BIGINT NOT NULL,
	failures BIGINT NOT NULL,
	retries BIGINT NOT NULL,
	duration_ms_sum FLOAT NOT NULL,
	duration_ms_max FLOAT NOT NULL,
	PRIMARY KEY (hour, server, task)
);


-- Reversión: DROP TABLE tel_http_hour, tel_booking_hour, tel_task_hour, tel_queue_hour, tel_health_hour, tel_log_offset; (con aprobación del dueño).
-- Es seguro: nada depende de ellas y la agregación vuelve a leer los logs que aún existan (90 días) con `scripts/telemetry_aggregate.py`.
