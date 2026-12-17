-- M1 · Almacén de datos (#222): esquema `booking_dw` en la misma MariaDB. GENERADO por scripts/warehouse_schema_sql.py: no se edita a mano.
-- MariaDB 10.5. Idempotente (IF NOT EXISTS). Aditivo: el código antiguo del otro servidor lo ignora.
-- Lo aplica el dueño con una cuenta con permisos de DDL, antes de activar WAREHOUSE_ENABLED. El usuario `booking` (el de la API) necesita
-- acceso al esquema; sustituye <usuario> por el nombre real y no lo pegues con contraseñas en ningún sitio:
--   GRANT SELECT, INSERT, UPDATE, DELETE ON booking_dw.* TO '<usuario>'@'%';

CREATE DATABASE IF NOT EXISTS booking_dw CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE booking_dw;


CREATE TABLE IF NOT EXISTS dim_client (
	local_id VARCHAR(32) NOT NULL,
	client_ref INTEGER NOT NULL,
	first_booking_day DATE NOT NULL,
	last_booking_day DATE NOT NULL,
	PRIMARY KEY (local_id, client_ref)
);
CREATE INDEX IF NOT EXISTS ix_dim_client_last ON dim_client (local_id, last_booking_day);

CREATE TABLE IF NOT EXISTS dim_service (
	service_id INTEGER NOT NULL,
	local_id VARCHAR(32) NOT NULL,
	name VARCHAR(45) NOT NULL,
	price NUMERIC(12, 2) NOT NULL,
	duration_min INTEGER NOT NULL,
	datetime_updated DATETIME NOT NULL,
	PRIMARY KEY (service_id)
);
CREATE INDEX IF NOT EXISTS ix_dim_service_local ON dim_service (local_id);

CREATE TABLE IF NOT EXISTS dim_worker (
	worker_id INTEGER NOT NULL,
	local_id VARCHAR(32) NOT NULL,
	name VARCHAR(35) NOT NULL,
	last_name VARCHAR(70),
	datetime_updated DATETIME NOT NULL,
	PRIMARY KEY (worker_id)
);
CREATE INDEX IF NOT EXISTS ix_dim_worker_local ON dim_worker (local_id);

CREATE TABLE IF NOT EXISTS etl_state (
	name VARCHAR(40) NOT NULL,
	value_dt DATETIME,
	value_id BIGINT NOT NULL,
	datetime_updated DATETIME NOT NULL,
	PRIMARY KEY (name)
);

CREATE TABLE IF NOT EXISTS fact_booking (
	local_id VARCHAR(32) NOT NULL,
	booking_id INTEGER NOT NULL,
	datetime_init DATETIME NOT NULL,
	datetime_end DATETIME NOT NULL,
	day DATE NOT NULL,
	weekday SMALLINT NOT NULL,
	hour SMALLINT NOT NULL,
	worker_id INTEGER,
	status CHAR(1) NOT NULL,
	price NUMERIC(12, 2) NOT NULL,
	duration_min INTEGER NOT NULL,
	lead_minutes INTEGER,
	reminder_consent CHAR(1) NOT NULL,
	origin CHAR(1) NOT NULL DEFAULT 'W',
	client_ref INTEGER,
	source_deleted BOOL NOT NULL,
	source_updated DATETIME,
	datetime_synced DATETIME NOT NULL,
	PRIMARY KEY (local_id, booking_id)
);
CREATE INDEX IF NOT EXISTS ix_fact_booking_client ON fact_booking (local_id, client_ref, datetime_init);
CREATE INDEX IF NOT EXISTS ix_fact_booking_day ON fact_booking (local_id, day);
CREATE INDEX IF NOT EXISTS ix_fact_booking_init ON fact_booking (local_id, datetime_init);

CREATE TABLE IF NOT EXISTS fact_booking_service (
	local_id VARCHAR(32) NOT NULL,
	booking_id INTEGER NOT NULL,
	service_id INTEGER NOT NULL,
	price NUMERIC(12, 2) NOT NULL,
	minutes INTEGER NOT NULL,
	PRIMARY KEY (local_id, booking_id, service_id)
);

CREATE TABLE IF NOT EXISTS fact_reminder (
	reminder_id INTEGER NOT NULL,
	local_id VARCHAR(32) NOT NULL,
	booking_id INTEGER NOT NULL,
	day DATE NOT NULL,
	channel VARCHAR(10) NOT NULL,
	status VARCHAR(10) NOT NULL,
	source_updated DATETIME NOT NULL,
	PRIMARY KEY (reminder_id)
);
CREATE INDEX IF NOT EXISTS ix_fact_reminder_booking ON fact_reminder (local_id, booking_id);
CREATE INDEX IF NOT EXISTS ix_fact_reminder_day ON fact_reminder (local_id, day);

CREATE TABLE IF NOT EXISTS sum_capacity_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	worker_id INTEGER NOT NULL,
	minutes INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, worker_id)
);

CREATE TABLE IF NOT EXISTS sum_client_month (
	local_id VARCHAR(32) NOT NULL,
	month DATE NOT NULL,
	client_ref INTEGER NOT NULL,
	bookings INTEGER NOT NULL,
	revenue NUMERIC(12, 2) NOT NULL,
	PRIMARY KEY (local_id, month, client_ref)
);

CREATE TABLE IF NOT EXISTS sum_consent_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	consent CHAR(1) NOT NULL,
	bookings INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, consent)
);

CREATE TABLE IF NOT EXISTS sum_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	worker_id INTEGER NOT NULL,
	active INTEGER NOT NULL,
	cancelled INTEGER NOT NULL,
	revenue NUMERIC(12, 2) NOT NULL,
	minutes INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, worker_id)
);

CREATE TABLE IF NOT EXISTS sum_hour (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	weekday SMALLINT NOT NULL,
	hour SMALLINT NOT NULL,
	bookings INTEGER NOT NULL,
	minutes INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, hour)
);

CREATE TABLE IF NOT EXISTS sum_origin_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	origin CHAR(1) NOT NULL,
	bookings INTEGER NOT NULL,
	revenue NUMERIC(12, 2) NOT NULL,
	PRIMARY KEY (local_id, day, origin)
);

CREATE TABLE IF NOT EXISTS sum_period_clients (
	local_id VARCHAR(32) NOT NULL,
	period CHAR(1) NOT NULL,
	period_start DATE NOT NULL,
	distinct_clients INTEGER NOT NULL,
	new_clients INTEGER NOT NULL,
	repeat_clients INTEGER NOT NULL,
	frozen_at DATETIME NOT NULL,
	PRIMARY KEY (local_id, period, period_start)
);

CREATE TABLE IF NOT EXISTS sum_reminder_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	channel VARCHAR(10) NOT NULL,
	status VARCHAR(10) NOT NULL,
	reminders INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, channel, status)
);

CREATE TABLE IF NOT EXISTS sum_service_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	service_id INTEGER NOT NULL,
	bookings INTEGER NOT NULL,
	revenue NUMERIC(12, 2) NOT NULL,
	minutes INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, service_id)
);

CREATE TABLE IF NOT EXISTS sum_service_pair_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	service_a INTEGER NOT NULL,
	service_b INTEGER NOT NULL,
	bookings INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, service_a, service_b)
);

CREATE TABLE IF NOT EXISTS sum_status_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	status CHAR(1) NOT NULL,
	bookings INTEGER NOT NULL,
	PRIMARY KEY (local_id, day, status)
);

CREATE TABLE IF NOT EXISTS sum_worker_service_day (
	local_id VARCHAR(32) NOT NULL,
	day DATE NOT NULL,
	worker_id INTEGER NOT NULL,
	service_id INTEGER NOT NULL,
	bookings INTEGER NOT NULL,
	revenue NUMERIC(12, 2) NOT NULL,
	PRIMARY KEY (local_id, day, worker_id, service_id)
);


-- Reversión: DROP DATABASE booking_dw; (con aprobación del dueño y backup). Es seguro: el almacén se reconstruye desde `booking` con el backfill.
