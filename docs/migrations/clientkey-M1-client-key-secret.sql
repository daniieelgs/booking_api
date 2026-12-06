-- K1 · Clave maestra del client_key: `client_key_secret` (#219).
-- MariaDB 10.5. Idempotente. Solo añade una tabla: no toca ninguna otra y no contiene datos de ningún cliente.
-- Va ANTES de desplegar el código que la lee (en el primario; el secundario comparte la BD).
-- `wrapped_key` = nonce (12 B) + clave maestra cifrada con AES-256-GCM (32 B) + etiqueta (16 B) = 60 B. La clave que la abre
-- (CLIENT_KEY_KEK) vive solo en el entorno del servidor, nunca aquí. Se rellena con `scripts/client_key.py init`.
CREATE TABLE IF NOT EXISTS client_key_secret (
    id INT NOT NULL AUTO_INCREMENT,
    version INT NOT NULL,
    wrapped_key VARBINARY(60) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_client_key_secret_version UNIQUE (version)
);
