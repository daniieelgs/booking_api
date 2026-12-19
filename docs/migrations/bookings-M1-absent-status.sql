-- M1 · Reservas: estado «Ausente» (#249). Añade la fila `N` al catálogo `status`. Aditivo e idempotente (se puede repetir).
-- Aplicar ANTES de desplegar el código nuevo: la base de datos la comparten los dos servidores y un servidor con código antiguo que leyera
-- una reserva `N` la trataría como modificable. El código nuevo exige que la fila exista para poder marcar una ausencia.
-- No hay cambios de esquema: `booking.status_id` ya apunta a `status`.
-- ATENCIÓN con el código mixto: mientras el primario ejecute una versión anterior a 1.4.6 (el secundario ya la tiene), el primario NO conoce `N`: al listar
-- reservas pasaría una ausente pasada a `D` en silencio y permitiría cancelarla o modificarla (con su email al cliente). No marcar ausencias reales en el
-- secundario hasta que el primario tenga el mismo código (probar solo con reservas de prueba), o desplegar ambos en la misma ventana.

-- `status.id` NO es AUTO_INCREMENT (db/init.sql: `id INT PRIMARY KEY`): el id va explícito (5, el mismo que usa db/init.sql).
INSERT INTO status (id, status, name)
SELECT 5, 'N', 'Absent' FROM DUAL
WHERE NOT EXISTS (SELECT 1 FROM status WHERE status = 'N' OR id = 5);

-- Comprobación: debe devolver 5 filas (P, C, D, X, N).
SELECT id, status, name FROM status ORDER BY id;

-- Reversión (solo si ninguna reserva usa ya el estado): DELETE FROM status WHERE status = 'N';
