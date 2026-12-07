-- M2 · Almacén de datos (#222): índices de `booking` que necesita el ETL y las lecturas de agenda. Aditivo y online en MariaDB 10.5.
-- Aplícalo en el primario (la BD es compartida) fuera del horario de apertura; en una tabla de este tamaño tarda segundos.
--   ix_booking_datetime_updated: el ETL lee `booking` por (datetime_updated, id) cada pocos minutos; sin índice sería un recorrido completo.
--   ix_booking_worker_datetime_init: agenda de un trabajador por rango (lo pedía el informe del pico de latencia del 05/12); independiente
--   de las estadísticas.

CREATE INDEX IF NOT EXISTS ix_booking_datetime_updated ON booking (datetime_updated, id);
CREATE INDEX IF NOT EXISTS ix_booking_worker_datetime_init ON booking (worker_id, datetime_init);

-- Reversión: DROP INDEX ix_booking_datetime_updated ON booking; DROP INDEX ix_booking_worker_datetime_init ON booking;
