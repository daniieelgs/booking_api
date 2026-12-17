-- Supresión de clientes (#224): una baja de recordatorios de alguien suprimido se conserva seudonimizada (`hmac:` + 64 hex = 69 caracteres), y `blocked_phone.phone_norm`
-- solo admite 20. Ensanchar una columna es compatible con el código antiguo (nunca escribe más de 20) y la tabla no se usa hasta el canal de WhatsApp (#132).
-- Ejecutar con la BD seleccionada. Idempotente: repetirlo no cambia nada.
ALTER TABLE blocked_phone MODIFY phone_norm VARCHAR(80) NOT NULL;

-- Comprobación: debe decir varchar(80).
SELECT COLUMN_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'blocked_phone' AND COLUMN_NAME = 'phone_norm';

-- Reversión (solo si no hay filas seudonimizadas): ALTER TABLE blocked_phone MODIFY phone_norm VARCHAR(20) NOT NULL;
