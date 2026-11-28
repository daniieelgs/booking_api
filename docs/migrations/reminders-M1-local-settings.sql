-- M1 · Recordatorios: ajustes por local (aditivo; el local nace apagado).
-- MariaDB 10.5. Idempotente: se puede aplicar dos veces. Aplicar el MISMO fichero en cada entorno.
-- Antes: backup reciente (docs/db-backups.md) y horas de baja carga.
-- El código antiguo que corre en el otro servidor ignora estas columnas (todas tienen valor por defecto o admiten NULL).

ALTER TABLE local_settings
    ADD COLUMN IF NOT EXISTS reminder_enabled BOOLEAN NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS reminder_activated_at DATETIME NULL,
    ADD COLUMN IF NOT EXISTS reminder_channel VARCHAR(10) NOT NULL DEFAULT 'email',
    ADD COLUMN IF NOT EXISTS reminder_rollout_mode VARCHAR(10) NOT NULL DEFAULT 'allowlist',
    ADD COLUMN IF NOT EXISTS reminder_rollout_percent INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS reminder_hours_before INT NOT NULL DEFAULT 24,
    ADD COLUMN IF NOT EXISTS reminder_quiet_start TIME NULL DEFAULT '21:00:00',
    ADD COLUMN IF NOT EXISTS reminder_quiet_end TIME NULL DEFAULT '08:00:00',
    ADD COLUMN IF NOT EXISTS reminder_min_minutes INT NOT NULL DEFAULT 60,
    ADD COLUMN IF NOT EXISTS reminder_buttons VARCHAR(20) NOT NULL DEFAULT 'cancel';

-- Reversión (solo con aprobación del dueño y backup): basta con apagar `reminder_enabled`; no hace falta borrar nada.
