-- M6 · Recordatorios: `local_reminder_excluded_phone` (teléfonos que no identifican a un cliente).
-- Requiere la tabla local. MariaDB 10.5. Idempotente. Solo añade una tabla: no toca ninguna otra.
-- Va ANTES de desplegar el código que la lee (en el primario; el secundario comparte la BD).
-- `reason` es texto libre ("test", "salon", "relleno"...). Se rellena con `scripts/excluded_phones.py`.
CREATE TABLE IF NOT EXISTS local_reminder_excluded_phone (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    phone_norm VARCHAR(20) NOT NULL,
    reason VARCHAR(100) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_excluded_phone_local_phone UNIQUE (local_id, phone_norm),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);
