-- M3 · Recordatorios: columnas de consentimiento e índices en `booking`. Requiere M2 (FK a `client`).
-- MariaDB 10.5. Idempotente salvo la FK (ver abajo). `booking` tiene unas miles de filas: rápido, pero en horas de baja carga.
-- Las reservas existentes y las que cree el código antiguo quedan con reminder_opt_in = 0 (no aceptan).

ALTER TABLE booking
    ADD COLUMN IF NOT EXISTS client_id INT NULL,
    ADD COLUMN IF NOT EXISTS reminder_opt_in BOOLEAN NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS reminder_opt_in_at DATETIME NULL,
    ADD COLUMN IF NOT EXISTS reminder_opt_in_text_version VARCHAR(20) NULL;

-- Índices: el barrido filtra por estado y ventana de la cita.
ALTER TABLE booking
    ADD INDEX IF NOT EXISTS ix_booking_status_datetime_init (status_id, datetime_init),
    ADD INDEX IF NOT EXISTS ix_booking_client_id (client_id);

-- La FK no admite IF NOT EXISTS: si ya existe, MariaDB devuelve un error de nombre duplicado que se puede ignorar.
ALTER TABLE booking
    ADD CONSTRAINT fk_booking_client FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE SET NULL;
