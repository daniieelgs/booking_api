-- M1 · Purga (#215): `session_token.datetime_expires`, la caducidad del JWT (`exp`) como UTC naive.
-- Solo AÑADE una columna NULL y un índice: no toca datos ni cambia ninguna consulta existente. MariaDB 10.5. Idempotente.
-- Va ANTES de desplegar el código que la escribe y la lee (en el primario; el secundario comparte la BD).
-- Las filas anteriores quedan con NULL y la purga no las toca (su caducidad se desconoce): se van sustituyendo al hacer login.
-- El índice permite purgar por lotes sin recorrer la tabla; la consulta de `token_in_blocklist_loader` es por clave primaria y no cambia.
ALTER TABLE session_token ADD COLUMN IF NOT EXISTS datetime_expires DATETIME NULL;
CREATE INDEX IF NOT EXISTS ix_session_token_datetime_expires ON session_token (datetime_expires);
