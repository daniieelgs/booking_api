-- M3 · Almacén de datos (#248): quién creó cada reserva. Columna `fact_booking.origin` y resumen `sum_origin_day`. Aditiva.
-- Para un almacén que ya aplicó warehouse-M1 (uno nuevo ya lo trae todo, porque M1 se genera desde el esquema). MariaDB 10.5, idempotente.
-- Aplícala ANTES de desplegar el código nuevo en el primario (el ETL escribe `origin`) y en cuanto el secundario lea el almacén (`/stats` lee `sum_origin_day`).
-- Requiere antes bookings-M2-origin.sql en la BD operacional. El usuario de la API ya tiene permisos sobre `booking_dw.*`.

USE booking_dw;

ALTER TABLE fact_booking
    ADD COLUMN IF NOT EXISTS origin CHAR(1) NOT NULL DEFAULT 'W' AFTER reminder_consent;

CREATE TABLE IF NOT EXISTS sum_origin_day (
    local_id VARCHAR(32) NOT NULL,
    day DATE NOT NULL,
    origin CHAR(1) NOT NULL,
    bookings INTEGER NOT NULL,
    revenue NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (local_id, day, origin)
);

-- Código mixto: si el secundario (con el código nuevo) creó reservas `S`/`O` antes de que el primario ejecutara el ETL nuevo, el almacén las tiene como 'W'. Tras
-- desplegar el primario, corrige esas filas con la BD operacional (sustituye <bd_operacional> por su nombre; misma instancia MariaDB) y repite el relleno de abajo:
--   UPDATE fact_booking f JOIN <bd_operacional>.booking b ON b.id = f.booking_id SET f.origin = b.origin WHERE f.origin <> b.origin;
-- Ejecútala con el ETL parado o en una ventana sin sincronizaciones (el `DELETE`+`INSERT` de `sum_origin_day` choca con una reconstrucción simultánea de un día).
--
-- Relleno de lo ya cargado: todas las reservas anteriores son 'W' (valor por defecto de la columna). Solo reservas activas (ni canceladas ni ausentes), como el
-- resto de resúmenes. Vacía y vuelve a calcular: se puede repetir sin duplicar.
DELETE FROM sum_origin_day;
INSERT INTO sum_origin_day (local_id, day, origin, bookings, revenue)
SELECT local_id, day, origin, COUNT(*), COALESCE(SUM(price), 0)
FROM fact_booking
WHERE status NOT IN ('X', 'N')
GROUP BY local_id, day, origin;

-- Comprobación: debe coincidir con la suma de `sum_day.active` y `sum_day.revenue`.
SELECT (SELECT COALESCE(SUM(bookings), 0) FROM sum_origin_day) AS origin_bookings, (SELECT COALESCE(SUM(active), 0) FROM sum_day) AS day_active;

-- Reversión: DROP TABLE sum_origin_day; ALTER TABLE fact_booking DROP COLUMN origin;
