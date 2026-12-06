-- P1 · Preferencias del cliente: catálogo `preference_purpose` y `client_preference` (#240).
-- Requiere la tabla client (reminders-M2). MariaDB 10.5. Idempotente. Solo añade tablas: no toca ninguna existente.
-- Va ANTES de desplegar el código que la lee y la escribe (en el primario; el secundario comparte la BD).
-- Después se rellena con `scripts/backfill_client_preferences.py` (ver docs/migrations/README.md).

-- Dominios cerrados como catálogo: añadir una finalidad (p. ej. `promotions`) es un INSERT, no un ALTER.
CREATE TABLE IF NOT EXISTS preference_purpose (
    code VARCHAR(20) NOT NULL,
    description VARCHAR(100) NOT NULL,
    PRIMARY KEY (code)
);
INSERT IGNORE INTO preference_purpose (code, description) VALUES
    ('reminders', 'Recordatorios de cita');

-- Decisión vigente de un cliente sobre una finalidad. `consent_text` es la copia del texto que vio y `datetime_created`
-- el instante UTC de la decisión (la prueba). Una decisión nueva sustituye a la anterior. Sin columnas NULL.
CREATE TABLE IF NOT EXISTS client_preference (
    id INT NOT NULL AUTO_INCREMENT,
    client_id INT NOT NULL,
    purpose VARCHAR(20) NOT NULL,
    accepted BOOLEAN NOT NULL,
    consent_text VARCHAR(255) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_client_preference_client_purpose UNIQUE (client_id, purpose),
    FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE CASCADE,
    FOREIGN KEY (purpose) REFERENCES preference_purpose (code)
);
