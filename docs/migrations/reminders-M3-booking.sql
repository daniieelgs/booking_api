-- M3 · Recordatorios: `booking.client_id` y los índices del barrido. Requiere M2 (FK a `client`).
-- MariaDB 10.5. Idempotente salvo la FK (ver abajo). `booking` tiene unas miles de filas: rápido, pero en horas de baja carga.
-- El código antiguo no conoce la columna (admite NULL); el consentimiento no vive aquí sino en `reminder_consent`.

ALTER TABLE booking
    ADD COLUMN IF NOT EXISTS client_id INT NULL;

-- Índices: el barrido filtra por estado y ventana de la cita.
ALTER TABLE booking
    ADD INDEX IF NOT EXISTS ix_booking_status_datetime_init (status_id, datetime_init),
    ADD INDEX IF NOT EXISTS ix_booking_client_id (client_id);

-- La FK no admite IF NOT EXISTS: si ya existe, MariaDB devuelve ERROR 1005 (errno 121) que se puede ignorar.
ALTER TABLE booking
    ADD CONSTRAINT fk_booking_client FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE SET NULL;
