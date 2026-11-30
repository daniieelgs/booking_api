-- M5 · Recordatorios: enlace de baja del email por local. Requiere M1. MariaDB 10.5. Aditivo e idempotente.
-- Es la URL de la página del frontend que da de baja el email (con `{booking_token}`, como cancel_link). NULL = el correo sale sin
-- enlace de baja (como cancel_link/update_link en local_settings). Ejemplo: https://<dominio>/recordatorios/baja/<id_del_local>/{booking_token}

ALTER TABLE local_reminder_settings
    ADD COLUMN IF NOT EXISTS unsubscribe_link VARCHAR(255) NULL DEFAULT NULL;
