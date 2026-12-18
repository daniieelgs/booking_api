-- M3 · Privacidad: páginas del local para descargar y eliminar los datos (#297). Requiere M1. MariaDB 10.5. Aditivo e idempotente.
-- Sustituye a la variable global PRIVACY_PAGE_URL: cada local tiene su propia web. Son las URL (https, sin `#`) a las que lleva el botón del correo;
-- el backend añade `#kind=...&token=...`. NULL = ese local no envía enlaces de privacidad (la respuesta pública sigue siendo el mismo 202).
-- Se rellenan por la API (PUT/PATCH /local, bloque `local_settings`) o con SQL. Ejemplo:
--   UPDATE local_settings SET privacy_access_url='https://<dominio>/privacidad', privacy_erasure_url='https://<dominio>/privacidad' WHERE local_id='<id>';

ALTER TABLE local_settings
    ADD COLUMN IF NOT EXISTS privacy_access_url VARCHAR(500) NULL DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS privacy_erasure_url VARCHAR(500) NULL DEFAULT NULL;
