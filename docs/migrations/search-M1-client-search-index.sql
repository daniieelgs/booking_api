-- M1 · Buscador de clientes (#267): índice de `booking` que cubre la búsqueda por nombre y correo. Aditivo y online en MariaDB 10.5.
-- Aplícalo en el primario (la BD es compartida) fuera del horario de apertura; en una tabla de unas decenas de miles de filas tarda segundos. El código antiguo lo ignora.
-- Sin él, buscar por nombre o correo lee cada fila de las reservas del local; con él recorre solo el índice (en una prueba con SQLite y 24 000 reservas de un local: de ~180 ms a ~16 ms).
--   Las columnas van en este orden para que `WHERE worker_id IN (...) AND client_name LIKE ...` use `worker_id` y se resuelva sin leer la tabla (índice cubriente).
CREATE INDEX IF NOT EXISTS ix_booking_worker_search ON booking (worker_id, client_name, client_email, client_id, datetime_init);

-- Comprobación: debe devolver una fila.
SELECT INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'booking' AND INDEX_NAME = 'ix_booking_worker_search' LIMIT 1;

-- Reversión: DROP INDEX ix_booking_worker_search ON booking;
