-- M4 · Recordatorios: `reminder_consent`, `reminder`, `reminder_enrollment`, `blocked_email` y `blocked_phone`.
-- Requiere M2 y la tabla booking. MariaDB 10.5. Idempotente. Los bloqueos son por destino y canal, no por cliente.

-- Decisión explícita sobre los recordatorios al crear una reserva. Sin fila = no acepta.
CREATE TABLE IF NOT EXISTS reminder_consent (
    id INT NOT NULL AUTO_INCREMENT,
    booking_id INT NOT NULL,
    accepted BOOLEAN NOT NULL,
    text_version VARCHAR(20) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_reminder_consent_booking UNIQUE (booking_id),
    FOREIGN KEY (booking_id) REFERENCES booking (id) ON DELETE CASCADE
);

-- Un recordatorio por reserva y hora de cita. `next_attempt_at` es un instante UTC. Sin columnas NULL.
CREATE TABLE IF NOT EXISTS reminder (
    id INT NOT NULL AUTO_INCREMENT,
    booking_id INT NOT NULL,
    appointment_start DATETIME NOT NULL,
    channel VARCHAR(10) NOT NULL,
    status VARCHAR(10) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    next_attempt_at DATETIME NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_reminder_booking_start UNIQUE (booking_id, appointment_start),
    KEY ix_reminder_status_next_attempt (status, next_attempt_at),
    CONSTRAINT ck_reminder_status CHECK (status IN ('pending', 'sending', 'sent', 'cancelled', 'moved', 'opted_out', 'blocked', 'no_contact', 'too_late', 'abandoned')),
    CONSTRAINT ck_reminder_channel CHECK (channel IN ('email', 'whatsapp')),
    CONSTRAINT ck_reminder_attempts CHECK (attempts >= 0),
    FOREIGN KEY (booking_id) REFERENCES booking (id) ON DELETE CASCADE
);

-- Inscripción de un cliente en el rollout de un canal. Sin fila = no inscrito.
CREATE TABLE IF NOT EXISTS reminder_enrollment (
    id INT NOT NULL AUTO_INCREMENT,
    client_id INT NOT NULL,
    channel VARCHAR(10) NOT NULL,
    source VARCHAR(12) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_enrollment_client_channel UNIQUE (client_id, channel),
    CONSTRAINT ck_enrollment_channel CHECK (channel IN ('email', 'whatsapp')),
    CONSTRAINT ck_enrollment_source CHECK (source IN ('allowlist', 'percent-25', 'percent-50', 'percent-100')),
    FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE CASCADE
);

-- Bajas por destino. `source`: unsubscribe (enlace del email) o staff (lo bloquea el salón a mano).
CREATE TABLE IF NOT EXISTS blocked_email (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    email_norm VARCHAR(100) NOT NULL,
    source VARCHAR(12) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_blocked_email_local_email UNIQUE (local_id, email_norm),
    CONSTRAINT ck_blocked_email_source CHECK (source IN ('unsubscribe', 'staff')),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

-- `source`: stop (respuesta "BAJA" por WhatsApp) o staff (lo bloquea el salón a mano).
CREATE TABLE IF NOT EXISTS blocked_phone (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    phone_norm VARCHAR(20) NOT NULL,
    source VARCHAR(12) NOT NULL,
    datetime_created DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_blocked_phone_local_phone UNIQUE (local_id, phone_norm),
    CONSTRAINT ck_blocked_phone_source CHECK (source IN ('stop', 'staff')),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);
