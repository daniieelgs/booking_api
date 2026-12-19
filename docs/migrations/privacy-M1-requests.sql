-- Registro de solicitudes de acceso y supresión (#223, #224). Aditiva e idempotente: no toca ninguna tabla existente, así que el código antiguo
-- sigue funcionando sobre la misma BD (que comparten los dos servidores). Ejecutar con la BD seleccionada (`mysql <bd> < fichero`).
-- No guarda correo ni teléfono en claro: un HMAC del identificador, el hash del token y, solo mientras el enlace esté vivo, el identificador cifrado (docs/privacy-requests.md).
CREATE TABLE IF NOT EXISTS privacy_request (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    kind VARCHAR(10) NOT NULL,
    channel VARCHAR(10) NOT NULL,
    identifier_hmac CHAR(64) NOT NULL,
    token_hash CHAR(64) NULL,
    identifier_enc TEXT NULL,
    phone_enc TEXT NULL,
    status VARCHAR(10) NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_expires DATETIME NULL,
    datetime_completed DATETIME NULL,
    admin_token_id CHAR(32) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_privacy_request_token (token_hash),
    KEY ix_privacy_request_identifier (local_id, identifier_hmac),
    CONSTRAINT ck_privacy_request_kind CHECK (kind IN ('access', 'erasure')),
    CONSTRAINT ck_privacy_request_channel CHECK (channel IN ('email', 'phone', 'admin')),
    CONSTRAINT ck_privacy_request_status CHECK (status IN ('sent', 'no_data', 'completed', 'failed', 'expired')),
    CONSTRAINT fk_privacy_request_local FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- `session_token.id` es CHAR(32): la columna se creó antes como INT y rompía las solicitudes por el canal administrador (500). Idempotente.
ALTER TABLE privacy_request MODIFY admin_token_id CHAR(32) NULL;

-- Reversión: DROP TABLE privacy_request;
