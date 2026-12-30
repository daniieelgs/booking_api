-- M1 · Servicios: columna `service.active`.
-- MariaDB 10.5. Aditiva e idempotente. Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos
-- servidores y el código antiguo ignora la columna nueva (tiene valor por defecto 1). Todos los servicios existentes quedan activos.

ALTER TABLE service
    ADD COLUMN IF NOT EXISTS active TINYINT(1) NOT NULL DEFAULT 1 AFTER description;

-- Comprobación: todos los servicios existentes en active = 1.
SELECT id, work_group_id, name, active FROM service ORDER BY work_group_id, id;

-- Reversión (solo antes de usar la funcionalidad): ALTER TABLE service DROP COLUMN active;
