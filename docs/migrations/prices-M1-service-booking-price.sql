-- M1 · Precio por reserva (#340): columna `service_booking.price` y disparador que la rellena.
-- MariaDB 10.5. Aditiva e idempotente. Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos
-- servidores y el código antiguo ignora la columna. El disparador copia el precio vigente del servicio en cada línea nueva, así
-- que las reservas creadas por un servidor todavía sin actualizar también quedan con su precio. NULL = precio vigente.

ALTER TABLE service_booking
    ADD COLUMN IF NOT EXISTS price DOUBLE NULL AFTER booking_id;

-- Una sola sentencia SET (sin DELIMITER): conserva las fechas que ya ponía el disparador de db/init.sql y añade el precio.
CREATE OR REPLACE TRIGGER before_insert_service_booking
BEFORE INSERT ON service_booking
FOR EACH ROW
SET NEW.datetime_created = NOW(),
    NEW.datetime_updated = NOW(),
    NEW.price = COALESCE(NEW.price, (SELECT price FROM service WHERE id = NEW.service_id));

-- Comprobación: la columna existe y el disparador la rellena.
SHOW COLUMNS FROM service_booking LIKE 'price';
SHOW TRIGGERS LIKE 'service_booking';

-- Reversión: volver a crear el disparador sin la línea de `price` y ALTER TABLE service_booking DROP COLUMN price;
-- (el código nuevo necesita la columna: revertir antes el código).
