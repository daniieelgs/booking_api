-- M4 · Recordatorios: `reminder`, `reminder_enrollment`, `blocked_email` y `blocked_phone`. Requiere M2 y la tabla booking.
-- MariaDB 10.5. Idempotente. Los bloqueos son por destino y canal, no por cliente.

CREATE TABLE IF NOT EXISTS reminder (
    id INT NOT NULL AUTO_INCREMENT,
    booking_id INT NOT NULL,
    client_id INT NULL,
    local_id CHAR(32) NOT NULL,
    channel VARCHAR(10) NOT NULL,
    appointment_start DATETIME NOT NULL,
    status VARCHAR(10) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    next_attempt_at DATETIME NULL,
    claimed_at DATETIME NULL,
    sent_at DATETIME NULL,
    message_id VARCHAR(255) NULL,
    skip_reason VARCHAR(20) NULL,
    last_error TEXT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_reminder_booking_start UNIQUE (booking_id, appointment_start),
    KEY ix_reminder_status_next_attempt (status, next_attempt_at),
    KEY ix_reminder_local_status (local_id, status),
    FOREIGN KEY (booking_id) REFERENCES booking (id) ON DELETE CASCADE,
    FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE SET NULL,
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reminder_enrollment (
    id INT NOT NULL AUTO_INCREMENT,
    client_id INT NOT NULL,
    channel VARCHAR(10) NOT NULL,
    source VARCHAR(20) NOT NULL,
    enrolled_at DATETIME NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_enrollment_client_channel UNIQUE (client_id, channel),
    FOREIGN KEY (client_id) REFERENCES client (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS blocked_email (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    email_norm VARCHAR(100) NOT NULL,
    source VARCHAR(20) NOT NULL,
    blocked_at DATETIME NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_blocked_email_local_email UNIQUE (local_id, email_norm),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS blocked_phone (
    id INT NOT NULL AUTO_INCREMENT,
    local_id CHAR(32) NOT NULL,
    phone_norm VARCHAR(20) NOT NULL,
    source VARCHAR(20) NOT NULL,
    blocked_at DATETIME NOT NULL,
    datetime_created DATETIME NOT NULL,
    datetime_updated DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_blocked_phone_local_phone UNIQUE (local_id, phone_norm),
    FOREIGN KEY (local_id) REFERENCES local (id) ON DELETE CASCADE
);
