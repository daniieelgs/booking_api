-- M2 · Recordatorios: tabla `client` (identidad de un cliente en un local, por su teléfono normalizado).
-- MariaDB 10.5. Idempotente. Solo es la identidad: preferencias y frecuencia se derivan de otras tablas.

CREATE TABLE IF NOT EXISTS client (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    phone_norm VARCHAR(20) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_client_local_phone UNIQUE (local_id, phone_norm),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Reversión: DROP TABLE client; solo si M3 y M4 ya se han revertido, con aprobación del dueño y backup.
