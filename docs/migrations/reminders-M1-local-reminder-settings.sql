-- M1 · Recordatorios: ajustes por local en tablas propias (no se toca `local_settings`). Aditivo.
-- MariaDB 10.5. Idempotente. Aplicar el MISMO fichero en cada entorno. `local.id` es CHAR(32) en producción.
-- Sin fila en `local_reminder_settings` = recordatorios apagados para ese local (no hace falta rellenar los existentes).

CREATE TABLE IF NOT EXISTS local_reminder_settings (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT 0,
    channel VARCHAR(10) NOT NULL DEFAULT 'email',
    rollout_mode VARCHAR(10) NOT NULL DEFAULT 'allowlist',
    rollout_percent INT NOT NULL DEFAULT 0,
    hours_before INT NOT NULL DEFAULT 24,
    min_minutes INT NOT NULL DEFAULT 60,
    show_update_button BOOLEAN NOT NULL DEFAULT 0,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_local_reminder_settings_local UNIQUE (local_id),
    CONSTRAINT ck_local_reminder_channel CHECK (channel IN ('email', 'whatsapp')),
    CONSTRAINT ck_local_reminder_rollout_mode CHECK (rollout_mode IN ('allowlist', 'percent', 'all')),
    CONSTRAINT ck_local_reminder_rollout_percent CHECK (rollout_percent BETWEEN 0 AND 100),
    CONSTRAINT ck_local_reminder_hours_before CHECK (hours_before > 0),
    CONSTRAINT ck_local_reminder_min_minutes CHECK (min_minutes >= 0),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Franja de silencio (opcional): sin fila = sin franja. Puede cruzar medianoche (inicio inclusivo, final exclusivo).
CREATE TABLE IF NOT EXISTS local_reminder_quiet_hours (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    quiet_start TIME NOT NULL,
    quiet_end TIME NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_local_reminder_quiet_hours_local UNIQUE (local_id),
    CONSTRAINT ck_local_reminder_quiet_hours CHECK (quiet_start <> quiet_end),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Marca de activación: la gestiona el SISTEMA (no editar a mano). El instante de activación es `datetime_created` (UTC).
CREATE TABLE IF NOT EXISTS local_reminder_activation (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_local_reminder_activation_local UNIQUE (local_id),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Reversión: basta con `enabled = 0` (o borrar la fila del local); las tablas pueden quedarse.
