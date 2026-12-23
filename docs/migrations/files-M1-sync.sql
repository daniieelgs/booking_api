-- M1 · Ficheros públicos: huella y origen para sincronizarlos entre servidores (#319, docs/file-sync.md).
-- MariaDB 10.5. Aditiva e idempotente. Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos
-- servidores y el código antiguo ignora las columnas nuevas (admiten NULL). Las filas existentes quedan sin huella hasta
-- ejecutar `python scripts/sync_files.py --register` en el servidor que tiene todos los ficheros.

ALTER TABLE file
    ADD COLUMN IF NOT EXISTS sha256 VARCHAR(64) NULL AFTER mimetype,
    ADD COLUMN IF NOT EXISTS source_url VARCHAR(200) NULL AFTER sha256;

-- Comprobación: las filas existentes tienen las dos columnas a NULL.
SELECT COUNT(*) AS ficheros, COUNT(sha256) AS con_huella, COUNT(source_url) AS con_origen FROM file;

-- Reversión (solo antes de usar la funcionalidad): ALTER TABLE file DROP COLUMN sha256, DROP COLUMN source_url;
