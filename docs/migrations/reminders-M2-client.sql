-- M2 · Recordatorios: tabla `client` (cliente de un local, reconocido por su teléfono normalizado).
-- MariaDB 10.5. Idempotente. `local.id` es CHAR(32) en producción.

CREATE TABLE IF NOT EXISTS client (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    phone_norm VARCHAR(20) NOT NULL,
    reminder_opt_in BOOLEAN NULL,
    reminder_opt_in_at DATETIME NULL,
    reminder_opt_in_source VARCHAR(20) NULL,
    reminder_opt_in_text_version VARCHAR(20) NULL,
    bookings_12m INT NOT NULL DEFAULT 0,
    active_months_12m INT NOT NULL DEFAULT 0,
    last_booking_at DATETIME NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_client_local_phone UNIQUE (local_id, phone_norm),
    KEY ix_client_local_last_booking (local_id, last_booking_at),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Reversión: DROP TABLE client; solo si M3 y M4 ya se han revertido, con aprobación del dueño y backup.
