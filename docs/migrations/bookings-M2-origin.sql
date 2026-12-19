-- M2 · Reservas: quién crea cada reserva (#248). Catálogo `booking_origin`, columna `booking.origin` y tabla `booking_staff_creation`.
-- MariaDB 10.5. Aditiva e idempotente (salvo la FK, ver abajo). Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos
-- servidores y el código antiguo ignora lo nuevo (la columna tiene valor por defecto). Todas las reservas existentes pasan a 'W' (web) sin tocar datos.
-- `booking` tiene unas miles de filas: el ALTER es rápido, pero en horas de baja carga.

CREATE TABLE IF NOT EXISTS booking_origin (
    code CHAR(1) NOT NULL,
    description VARCHAR(60) NOT NULL,
    PRIMARY KEY (code)
);

INSERT IGNORE INTO booking_origin (code, description) VALUES
    ('W', 'Cliente desde la web pública'),
    ('S', 'Peluquero desde el backoffice'),
    ('O', 'Dueña del local desde el backoffice'),
    ('A', 'Administrador del sistema');

ALTER TABLE booking
    ADD COLUMN IF NOT EXISTS origin CHAR(1) NOT NULL DEFAULT 'W' AFTER client_id;

-- La FK no admite IF NOT EXISTS: si ya existe, MariaDB devuelve ERROR 1005 (errno 121) que se puede ignorar, pero entonces el script se detiene aquí: ejecútalo con
-- `--force` (o vuelve a lanzar solo lo que falta). Añadir la FK reconstruye `booking`: en horas de baja carga.
ALTER TABLE booking
    ADD CONSTRAINT fk_booking_origin FOREIGN KEY (origin) REFERENCES booking_origin (code);

CREATE TABLE IF NOT EXISTS booking_staff_creation (
    booking_id INT NOT NULL,
    worker_id INT NOT NULL,
    PRIMARY KEY (booking_id),
    CONSTRAINT fk_booking_staff_creation_booking FOREIGN KEY (booking_id) REFERENCES booking (id) ON DELETE CASCADE,
    CONSTRAINT fk_booking_staff_creation_worker FOREIGN KEY (worker_id) REFERENCES worker (id) ON DELETE CASCADE
);

-- Comprobación: todas las reservas existentes en 'W'; 4 orígenes en el catálogo.
SELECT origin, COUNT(*) FROM booking GROUP BY origin;
SELECT code, description FROM booking_origin ORDER BY code;

-- Reversión (solo antes de usar la funcionalidad): DROP TABLE booking_staff_creation; ALTER TABLE booking DROP FOREIGN KEY fk_booking_origin, DROP COLUMN origin; DROP TABLE booking_origin;
