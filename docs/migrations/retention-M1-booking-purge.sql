-- M1 · Retención (#220): `service_booking.booking_id` con `ON DELETE CASCADE` y tabla `local_retention_settings`.
-- MariaDB 10.5. Idempotente. Aplicar ANTES de desplegar el código nuevo y en horas de poca carga (cambiar la FK reconstruye `service_booking`, que tiene
-- decenas de miles de filas: segundos). La BD la comparten los dos servidores; el código antiguo ignora ambos cambios.
-- Por qué: `service_booking` era la única hija de `booking` sin cascada; sin ella no se puede borrar una reserva con servicios. El código del borrado
-- también la borra a mano, pero la cascada deja el esquema coherente (`reminder`, `reminder_consent` y `booking_staff_creation` ya la tienen).

-- Ejecutar con la BD seleccionada (`USE <bd>` o `mysql <bd>`): sin ella `DATABASE()` es NULL. Ensayar antes en la réplica de docs/staging.md.
SET SESSION lock_wait_timeout = 5;  -- si hay una transacción larga sobre `booking`, falla rápido en vez de encolar todas las reservas detrás del ALTER

-- 1) Cascada. El nombre de la FK depende de cómo se creó la tabla: se busca en vez de suponerlo. Si ya es CASCADE no hace nada.
SET @fk := (SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'service_booking' AND COLUMN_NAME = 'booking_id' AND REFERENCED_TABLE_NAME = 'booking' LIMIT 1);
SET @rule := (SELECT DELETE_RULE FROM information_schema.REFERENTIAL_CONSTRAINTS
              WHERE CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = 'service_booking' AND CONSTRAINT_NAME = @fk);
SET @ddl := IF(@fk IS NULL, 'SELECT ''service_booking.booking_id no tiene FK: revisar a mano'' AS aviso',
               IF(@rule = 'CASCADE', 'SELECT ''ya tiene ON DELETE CASCADE'' AS info',
                  CONCAT('ALTER TABLE service_booking DROP FOREIGN KEY `', @fk, '`, ADD CONSTRAINT fk_service_booking_booking FOREIGN KEY (booking_id) REFERENCES booking (id) ON DELETE CASCADE')));
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- 2) Plazo por local. Sin fila = el valor por defecto del código (18 meses); el código lo acota entre RETENTION_BOOKING_MONTHS_MIN y _MAX.
CREATE TABLE IF NOT EXISTS local_retention_settings (
    local_id CHAR(32) NOT NULL,
    booking_pii_months INT NOT NULL DEFAULT 18,
    PRIMARY KEY (local_id),
    CONSTRAINT ck_local_retention_booking_months CHECK (booking_pii_months > 0),
    CONSTRAINT fk_local_retention_settings_local FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- Comprobación: la regla debe ser CASCADE.
SELECT CONSTRAINT_NAME, DELETE_RULE FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = 'service_booking';

-- Reversión: DROP TABLE local_retention_settings; y volver a crear la FK de service_booking sin ON DELETE CASCADE (el código sigue funcionando: borra las filas a mano).
