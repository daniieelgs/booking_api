-- M1 · Grupos de trabajo: columna `work_group.active` (#317).
-- MariaDB 10.5. Aditiva e idempotente. Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos
-- servidores y el código antiguo ignora la columna nueva (tiene valor por defecto 1). Todos los grupos existentes quedan activos.

ALTER TABLE work_group
    ADD COLUMN IF NOT EXISTS active TINYINT(1) NOT NULL DEFAULT 1 AFTER local_id;

-- Comprobación: todos los grupos existentes en active = 1.
SELECT id, local_id, name, active FROM work_group ORDER BY local_id, id;

-- Reversión (solo antes de usar la funcionalidad): ALTER TABLE work_group DROP COLUMN active;
