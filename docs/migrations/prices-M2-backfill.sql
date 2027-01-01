-- M2 · Precio por reserva (#340): rellena las líneas anteriores a M1 con el precio que tenía cada servicio al crearse la línea.
-- Después de M1. Idempotente: solo escribe donde `price` es NULL. No toca `booking`.
-- Es un arreglo de datos de una sola vez para los precios cambiados el 01/01/2027 (horas del servidor de BD); no reconstruye
-- cambios anteriores.
--
-- ANTES de aplicar, comprobar que no ha habido más cambios de precio (si los hay, añadirlos aquí: cada línea toma el precio
-- anterior al primer cambio posterior a su creación) y que no hay líneas sin fecha:
--   SELECT id, name, price, datetime_updated FROM service WHERE datetime_updated >= '2027-01-01' ORDER BY datetime_updated;
--   SELECT COUNT(*) FROM service_booking WHERE datetime_created IS NULL;

UPDATE service_booking AS sb
JOIN service AS s ON s.id = sb.service_id
SET sb.price = CASE
        WHEN sb.service_id = 12 AND sb.datetime_created < '2027-01-01 16:44:28' THEN 14  -- Corte sénior (ahora 15)
        WHEN sb.service_id = 2  AND sb.datetime_created < '2027-01-01 16:49:25' THEN 27  -- Corte y barba (ahora 30)
        WHEN sb.service_id = 1  AND sb.datetime_created < '2027-01-01 16:54:53' THEN 17  -- Corte de cabello (ahora 20)
        WHEN sb.service_id = 6  AND sb.datetime_created < '2027-01-01 16:58:17' THEN 15  -- Barba y afeitado de cabeza (ahora 17)
        WHEN sb.service_id = 5  AND sb.datetime_created < '2027-01-01 17:27:22' THEN 15  -- Corte de niño (ahora 16)
        ELSE s.price
    END
WHERE sb.price IS NULL;

-- Comprobación: sin líneas vacías, y cuántas quedan con un precio distinto del actual, por servicio y estado.
SELECT COUNT(*) AS sin_precio FROM service_booking WHERE price IS NULL;
SELECT sb.service_id, st.status, COUNT(*) AS lineas, SUM(sb.price) AS importe
FROM service_booking sb
JOIN service s ON s.id = sb.service_id
JOIN booking b ON b.id = sb.booking_id
JOIN status st ON st.id = b.status_id
WHERE sb.price <> s.price
GROUP BY sb.service_id, st.status
ORDER BY sb.service_id, st.status;

-- Reversión: UPDATE service_booking SET price = NULL; (NULL = precio vigente).
