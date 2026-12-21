# Recordatorios de reserva (runbook)

Recordatorio por email, ~24 h antes de la cita, con consentimiento del cliente. Este documento es para quien **activa y vigila** el sistema (el dueño o una sesión que él supervise). Issue paraguas: #133. Diseño de datos: [`db-diagram.puml`](db-diagram.puml) y [`migrations/README.md`](migrations/README.md). Entrega de emails en general: [`email-system.md`](email-system.md).

> **Producción:** nada de lo de aquí se ejecuta contra el primario sin el dueño, en horas de baja carga (fuera del horario de apertura). Los ejemplos usan `ID_DEL_LOCAL` y dominios de ejemplo: sustitúyelos. Todas las sentencias SQL de este documento están probadas contra una MariaDB 10.5.19 real (`tests/integration/services/test_reminders_runbook_sql.py`).

## 1. Cómo funciona (en 30 segundos)

1. Al reservar, el frontend manda `reminder_opt_in` (casilla opcional). El backend guarda la decisión en `reminder_consent` (con el texto que vio el cliente) y enlaza la reserva a su `client` por teléfono (esto último se hace **siempre**, esté o no activado el sistema). Desde el backoffice (`POST /booking`) el personal puede mandar el mismo campo para registrar lo que le ha dicho el cliente: `true`/`false` solo si lo ha dicho; si no, se omite. El texto guardado es el de la casilla web; la reserva queda identificada como del personal por `booking.origin`.
2. Cada `REMINDER_SWEEP_MINUTES` (5) el **barrido** (`reminder_sweep`, cola `reminders`) busca reservas confirmadas, con consentimiento y dentro de la ventana, crea su fila `reminder` (una por reserva y hora de cita) y encola el envío de las que ya vencen.
3. `send_reminder_task` reclama la fila (atómicamente), **revalida con los datos de ahora** (reserva confirmada y a la misma hora, email, consentimiento vigente, email no bloqueado, más de `min_minutes` de antelación) y envía. Si falla, reintenta con espera lineal (`REMINDER_RETRY_MINUTES` × nº de intento, hasta `REMINDER_MAX_ATTEMPTS`) y después queda `abandoned`.
4. El cliente puede darse de baja desde el enlace del correo (se bloquea ese email en ese local) y cancelar la cita desde el botón.

Estados de `reminder.status`: vivos `pending` (esperando su hora, o reintento si `attempts > 0`) y `sending`; `sent`; terminales `cancelled`, `moved`, `opted_out`, `blocked`, `no_contact`, `too_late`, `abandoned`.

## 2. Los interruptores, de fuera a dentro

Para que un cliente reciba un recordatorio tienen que estar **todos** encendidos:

| Nivel | Dónde | Efecto si está apagado |
|---|---|---|
| Sistema | `REMINDER_ENABLED` (entorno del servidor) | **Ese servidor no envía**: no se programa el barrido ni se envía nada. No afecta a la casilla ni al consentimiento, que dependen solo del local (BD compartida), así que ambos servidores responden igual (#187). |
| Local | `local_reminder_settings.enabled` | Ese local no se barre ni se le envía nada, y `GET .../consent` devuelve `reminders_enabled=false` (la web no pinta la casilla). Sin fila de ajustes = apagado. |
| Despliegue | `rollout_mode` (`allowlist`, `percent`, `all`) + `reminder_enrollment` | En `allowlist` y `percent` solo reciben los clientes inscritos; `all` no exige inscripción. |
| Cliente | `reminder_consent` (casilla) y bloqueos | Sin consentimiento aceptado, o con el email bloqueado, no se envía. |
| Teléfono | `local_reminder_excluded_phone` (§10) | Un teléfono excluido no cuenta como cliente: no se inscribe en `allowlist`/`percent`, no recibe WhatsApp y su consentimiento se mira solo por reserva. El email sigue igual en modo `all`. |

`REMINDER_ENABLED` se fija al arrancar: **cambiarlo exige reiniciar** la web, el worker de `reminders` y el beat (el barrido solo se programa si estaba encendido al arrancar). Va en `true` solo en el **primario**; el secundario se queda en `false` (su beat no programa nada, pero sí capta la casilla y guarda el consentimiento como el primario, porque comparten BD). Aunque ambos servidores barrieran, la `UNIQUE (booking_id, appointment_start)` y el claim de la fila impiden duplicados.

## 3. Antes de activar el primer local (lista de comprobación)

- [ ] Migraciones M1–M5 aplicadas ([`migrations/README.md`](migrations/README.md)), con backup reciente y `GET /health` en `ok`. **Antes de desplegar el código nuevo en cualquier servidor** (sin `booking.client_id` fallan todas las lecturas de reservas).
- [ ] Los contenedores **`reminder-worker`** (cola `reminders`) y **`reminder-beat`** desplegados y sanos (aislamiento propio: [`infrastructure.md`](infrastructure.md#recordatorios-de-reserva-contenedores-aislados)). Sin worker, las filas se crean pero nadie las envía; sin beat no hay barrido.
- [ ] **Frontend desplegado con la casilla** de consentimiento y la página de baja. Sin casilla nadie acepta, así que no se enviaría ningún recordatorio. Contrato: `GET /api/v1/reminder/local/{local_id}/consent` y `reminder_opt_in` en el POST de la reserva.
- [ ] **Plantilla** `email_reminder.html` subida al local **en cada servidor** como página (como las demás plantillas; su `<title>` es el asunto del correo; ejemplo neutro y cómo subirla en [`email-system.md`](email-system.md#plantillas-subir-y-bloques-opcionales)). El bloque `UNSUBSCRIBE` se elimina solo si el local no tiene enlace de baja y el bloque `UPDATE` (botón de cambiar), si no tiene `local_settings.update_link`. Comprueba además que `local_settings.cancel_link` está configurado (con `{booking_token}`): el botón de cancelar del recordatorio lo usa y, si falta, el log avisa pero el correo sale con el botón sin destino.
- [ ] **Migración M6 aplicada y lista de teléfonos excluidos cargada** (§10): los números de prueba, del salón y de relleno no deben contar como clientes en el despliegue por porcentaje. Se hace **antes** de inscribir a nadie.
- [ ] **`backfill_clients.py`** ejecutado (primero con `--dry-run`): las reservas nuevas ya se enlazan solas, el relleno cubre el histórico y **conserva `datetime_updated`** de cada reserva (el trigger de `booking` lo reescribiría: ver `docs/migrations/README.md`). El despliegue por porcentaje puntúa a los clientes con ese vínculo.
- [ ] Proveedor SMTP y cuota del local comprobados ([`email-system.md`](email-system.md)): los recordatorios usan la misma rotación y las mismas cuotas que el resto de correos.
- [ ] `DATABASE_TIMEZONE` igual que el `TZ` del contenedor de la base de datos (`Europe/Madrid`, el defecto): los triggers de `booking` escriben `datetime_created` con la hora del servidor de BD, no en UTC, y de ahí sale cuándo vence el recordatorio de una reserva tardía.
- [ ] `REMINDER_ENABLED=true` en el primario y servicios reiniciados. Con él encendido pero sin ninguna fila de ajustes **no se envía nada**.

## 4. Activar un local

Siempre en transacción y con `WHERE local_id`. Las sentencias empiezan con `SET @local_id = ...`; sustituye el id y ejecuta el bloque entero.

**4.1. Crear los ajustes, apagados** (los defectos son `channel='email'`, `hours_before=24`, `min_minutes=60`, `consent_text` estándar):

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
INSERT INTO local_reminder_settings (local_id, enabled, rollout_mode, datetime_created, datetime_updated)
VALUES (@local_id, 0, 'allowlist', UTC_TIMESTAMP(), UTC_TIMESTAMP());
SELECT local_id, enabled, channel, rollout_mode, rollout_percent, hours_before, min_minutes, consent_text, unsubscribe_link
  FROM local_reminder_settings WHERE local_id = @local_id;
COMMIT;
```

**4.2. Franja de silencio** (recomendada 21:00–08:00; sin fila = sin franja). Nada sale mientras dura: si el momento ideal de un recordatorio cae dentro, se adelanta al **inicio** de la franja (nunca se retrasa), y si le toca durante la franja (p. ej. una reserva tardía) espera a que termine:

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
INSERT INTO local_reminder_quiet_hours (local_id, quiet_start, quiet_end, datetime_created, datetime_updated)
VALUES (@local_id, '21:00:00', '08:00:00', UTC_TIMESTAMP(), UTC_TIMESTAMP());
SELECT local_id, quiet_start, quiet_end FROM local_reminder_quiet_hours WHERE local_id = @local_id;
COMMIT;
```

**4.3. Enlace de baja, texto de la casilla y tiempos.** `unsubscribe_link` es la URL de la página del frontend que da de baja el email; debe empezar por `http://` o `https://` y contener `{booking_token}` (como `cancel_link`); `NULL` = el correo sale sin enlace de baja. Un valor que no cumpla esto deja el local **apagado** (se registra el error una vez por carga de ajustes). `consent_text` es lo que ve el cliente junto a la casilla y se copia en cada consentimiento. `hours_before` son horas reales de antelación; `min_minutes` es el mínimo de antelación para enviar (por debajo el recordatorio pasa a `too_late`):

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
UPDATE local_reminder_settings
   SET unsubscribe_link = CONCAT('https://www.example.com/recordatorios/baja/', @local_id, '/{booking_token}'),
       consent_text = 'Quiero recibir recordatorios de mi cita por correo electrónico.',
       hours_before = 24, min_minutes = 60, datetime_updated = UTC_TIMESTAMP()
 WHERE local_id = @local_id;
SELECT ROW_COUNT() AS filas_cambiadas;  -- debe ser 1
SELECT unsubscribe_link, consent_text, hours_before, min_minutes FROM local_reminder_settings WHERE local_id = @local_id;
COMMIT;
```

**4.4. Inscribir a los primeros clientes** (lista pequeña, ver §6) y solo entonces:

**4.5. Activar:**

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
UPDATE local_reminder_settings SET enabled = 1, datetime_updated = UTC_TIMESTAMP() WHERE local_id = @local_id;
SELECT ROW_COUNT() AS filas_cambiadas;  -- debe ser 1; si es 0, el local no tiene fila (haz 4.1) o ya estaba activado
SELECT local_id, enabled, rollout_mode, rollout_percent FROM local_reminder_settings WHERE local_id = @local_id;
COMMIT;
```

### Cuándo se aplica un cambio (retardo)

- Los ajustes se cargan en memoria con un TTL de `REMINDER_SETTINGS_CACHE_SECONDS` (60 s) **por proceso**: un cambio se ve, como mucho, a los 60 s.
- Después hay que esperar al siguiente barrido (cada `REMINDER_SWEEP_MINUTES`, 5 min). Cuenta con **hasta ~6 minutos** entre el `COMMIT` y la primera fila nueva. Las tareas de envío que ya estaban encoladas usan los ajustes que ven en ese momento.
- **Marca de activación.** La primera vez que el sistema ve un local activado estampa `local_reminder_activation.datetime_created` (UTC) y la borra cuando lo ve apagado. Solo se crean recordatorios cuyo envío vence **en o después** de esa marca: activar un local **no** provoca una ráfaga de recordatorios atrasados (las reservas que ya existían y cuyo momento de envío ya pasó se quedan sin recordatorio; las que se hagan después de activar sí lo reciben, aunque sea con poca antelación). Si apagas y vuelves a encender, espera **más que el TTL** entre ambas cosas: si ningún proceso llega a ver el local apagado, la marca no se reinicia (y no pasa nada); si la ve, se reinicia y se aplica la regla anterior.

## 5. Vigilar: consultas de revisión

Resumen agregado por local (solo lectura; ver su cabecera):

```
python scripts/reminder_review.py                       # todos los locales, últimos 30 días
python scripts/reminder_review.py --local ID_DEL_LOCAL --days 7
python scripts/reminder_review.py --json
```

Cómo leer los contadores: `sent` enviados; `pending` esperando su hora; `retrying` = el "failed" del diseño (`pending` con intentos fallidos); `sending_expired` = un worker murió a mitad de envío y el barrido lo rescatará (si **no baja** entre pasadas, algo va mal); `abandoned` = agotó los intentos; `cancelled`/`moved`/`opted_out`/`blocked`/`no_contact`/`too_late` = omitidos al revalidar. `due_now` = los que ya tocan y aún no han salido (si crece, la cola va retrasada o el worker está parado).

El mismo resumen en SQL (estados de un local) y la lista de los atascados:

```sql
SET @local_id = 'ID_DEL_LOCAL';
SELECT r.status, (r.attempts > 0) AS con_intentos, COUNT(*) AS n
  FROM reminder r JOIN booking b ON b.id = r.booking_id
 WHERE b.worker_id IN (SELECT gw.worker_id FROM work_group_worker gw JOIN work_group g ON g.id = gw.work_group_id
                        WHERE g.local_id = @local_id)
 GROUP BY r.status, con_intentos ORDER BY r.status;

SELECT r.id, r.booking_id, r.appointment_start, r.status, r.attempts, r.next_attempt_at
  FROM reminder r JOIN booking b ON b.id = r.booking_id
 WHERE b.worker_id IN (SELECT gw.worker_id FROM work_group_worker gw JOIN work_group g ON g.id = gw.work_group_id
                        WHERE g.local_id = @local_id)
   AND ((r.status = 'sending' AND r.next_attempt_at <= UTC_TIMESTAMP())
        OR (r.status = 'pending' AND r.next_attempt_at <= UTC_TIMESTAMP() - INTERVAL 30 MINUTE))
 ORDER BY r.next_attempt_at LIMIT 50;
```

Los motivos de cada fallo no están en la BD sino en el log (`Reminder '<id>' failed (attempt N)`, `... skipped: <motivo>`, `Reminder sweep: ...` con los contadores de cada pasada).

### Avisos automáticos (log) y comprobaciones desde fuera

Cada envío deja su rastro en el log con el uuid de la tarea (`Reminder '<id>' sent.`, `failed (attempt N); status: ...`, `skipped: <motivo>`). Al final de **cada barrido**, además, se comprueban unos pocos contadores baratos y, si algo va mal, se escribe una línea que se encuentra con un solo `grep "Reminder alert"` en el log del `reminder-worker`:

| Aviso | Nivel | Salta cuando | Qué hacer |
|---|---|---|---|
| `[retrying]` | ERROR | hay más de `REMINDER_ALERT_RETRYING` (20) recordatorios con algún intento fallido | Proveedores SMTP caídos o sin cuota ([`email-system.md`](email-system.md)); mira el log de `failed`. |
| `[abandoned]` | ERROR | un recordatorio ha agotado sus intentos desde el barrido anterior (se mira hasta dos intervalos atrás) | Mira por qué falló cada intento; el recordatorio **no se reenvía** solo. |
| `[sending_expired]` | ERROR | quedan filas `sending` con el claim caducado **después** del rescate del propio barrido | El rescate no funciona: revisa el log del barrido (`errors=`). |
| `[recovered]` | WARNING | el barrido rescató claims caducados | Un worker murió a mitad de un envío (reinicio, memoria): posible duplicado. Mira el contenedor. |
| `[overdue]` | ERROR | hay recordatorios que ya tocaban hace más de `REMINDER_ALERT_OVERDUE_MINUTES` (30) y siguen sin enviarse | Worker atascado o cola retrasada (`LLEN reminders` en Redis, ver `infrastructure.md`). |

Solo cuentan los **locales activados**; el `overdue` ignora a los que están en su franja de silencio o acaban de salir de ella (lo que venció durante el silencio sale al terminar, no es un retraso). Cada línea de barrido (`Reminder sweep: ...`) lleva también los contadores `retrying`, `overdue`, `sending_expired`, `abandoned` y la lista `alerts`. Los umbrales se ajustan con `REMINDER_ALERT_RETRYING` y `REMINDER_ALERT_OVERDUE_MINUTES` (`.env.example`).

**Vigila también los reinicios.** Tras desplegar y de vez en cuando: `docker logs --since 24h docker-autoheal-1` no debe mostrar reinicios del `reminder-worker`. Si los hay, el healthcheck (`scripts/celery_ping.py`, un ping ligero sin cargar la app) está fallando o el worker se cuelga de verdad: mira su log y la salida de `docker exec docker-reminder-worker-1 python scripts/celery_ping.py reminders@$(hostname)`.

**Qué no cubre el log: el worker parado.** El barrido corre **dentro** del `reminder-worker`: si está parado o colgado no hay barrido ni aviso. Eso se vigila desde fuera:

```
scripts/smoke_test.sh --url <api> --reminder-worker docker-reminder-worker-1 --expect-reminders on [--sudo]
```

Comprueba que `REMINDER_ENABLED` vale lo esperado **en ese servidor** (lee el valor dentro del contenedor, con el mismo `.env` que usan los procesos): `off` en el secundario y en el primario mientras no haya ningún local activado, `on` en el primario cuando los recordatorios estén en marcha; con `on`, además, que el worker de recordatorios (`reminders@host`) contesta al ping. Úsalo tras cada despliegue. El healthcheck del contenedor (con `autoheal` en el primario) y `scripts/reminder_review.py` (`due_now` creciendo) completan la vigilancia. **`/health` no incluye nada de esto a propósito**: un fallo de recordatorios no debe degradar la API de las reservas.

## 6. Despliegue gradual

`scripts/reminder_rollout.py` (ver su cabecera; lógica en `helpers/ReminderRollout.py`). Siempre con `--local ID_DEL_LOCAL`; lo que escribe pide `--yes` o `--dry-run`. La inscripción es persistente y auditable (`reminder_enrollment.source`); subir el porcentaje **solo añade** y no toca ningún recordatorio ya creado.

| Etapa | Cómo | Quién recibe |
|---|---|---|
| 0. Lista | `allow --phone ...` (o `--file`), modo `allowlist` | solo los inscritos a mano (el círculo del dueño) |
| 1. 25 % | `advance --percent 25` | + el 25 % de clientes más frecuentes |
| 2. 50 % | `advance --percent 50` | + hasta el 50 % |
| 3. 100 % | `advance --percent 100` y después `mode all` | todos, sin inscripción |

Frecuencia = meses distintos con cita en 12 meses, después número de citas, después cita más reciente (desempate por id: orden determinista). El porcentaje es de **todos los clientes del local**; el consentimiento se comprueba después. Los clientes nuevos no se inscriben solos en `percent`: repite `advance` con la misma etapa (en `all` no hace falta). Siempre `--dry-run` primero.

**Criterios orientativos para avanzar** (ajústalos con el dueño): al menos 48 h en la lista y ~1 semana en cada porcentaje; todos los recordatorios esperados han salido (`due_now` ~ 0 entre pasadas); `abandoned` y `retrying` insignificantes (< 1–2 % de los enviados); `sending_expired` siempre vuelve a 0; las bajas (`blocked_emails` por `unsubscribe`) y las quejas son bajas; la cuota SMTP tiene margen. Revisa también el correo real recibido (asunto, botones, enlace de baja).

**Apagar o retroceder** si: crecen `abandoned` o `retrying` sin recuperarse, hay quejas o rebotes, la cuota SMTP está en riesgo o el log muestra errores repetidos. Retroceso de una etapa: `rollback --stage N` (da de baja solo las inscripciones de esa etapa y baja el porcentaje a la anterior); `mode allowlist` vuelve a la lista; el apagado de un local o del sistema es el §8.

## 7. Bloqueos manuales

La baja del cliente crea sola su fila en `blocked_email` (`source='unsubscribe'`). El personal puede bloquear o desbloquear un email a mano (`source` admite `unsubscribe`, `stop` y `staff`; el email va en minúsculas y sin espacios). El bloqueo es por **email y por local**, no por cliente:

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
INSERT INTO blocked_email (local_id, email_norm, source, datetime_created)
VALUES (@local_id, 'cliente@example.com', 'staff', UTC_TIMESTAMP());
SELECT local_id, email_norm, source FROM blocked_email WHERE local_id = @local_id AND email_norm = 'cliente@example.com';
COMMIT;

START TRANSACTION;
DELETE FROM blocked_email WHERE local_id = @local_id AND email_norm = 'cliente@example.com';
SELECT ROW_COUNT() AS filas_borradas;  -- debe ser 1
COMMIT;
```

## 8. Apagar

**Un local** (el barrido deja de crear filas y de encolar en ≤ 60 s + 1 pasada; las tareas ya encoladas terminan sin enviar y **sin gastar un intento**, la fila sigue `pending`):

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
UPDATE local_reminder_settings SET enabled = 0, datetime_updated = UTC_TIMESTAMP() WHERE local_id = @local_id;
SELECT ROW_COUNT() AS filas_cambiadas;  -- debe ser 1
COMMIT;
```

**Qué pasa con lo que ya estaba creado.** Las filas `pending` **se conservan**: si reactivas el local, las que sigan siendo válidas (la cita no ha pasado ni está a menos de `min_minutes`) **se enviarán**, aunque la marca de activación se haya reiniciado (la marca solo limita la creación de filas nuevas). Si no quieres eso, descártalas antes (quedan `abandoned`, no se reenvían nunca):

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
UPDATE reminder r JOIN booking b ON b.id = r.booking_id
   SET r.status = 'abandoned', r.datetime_updated = UTC_TIMESTAMP()
 WHERE r.status = 'pending'
   AND b.worker_id IN (SELECT gw.worker_id FROM work_group_worker gw JOIN work_group g ON g.id = gw.work_group_id
                        WHERE g.local_id = @local_id);
SELECT ROW_COUNT() AS filas_descartadas;
COMMIT;
```

**Todo el sistema:** `REMINDER_ENABLED=false` en el primario y reiniciar la web, el worker de `reminders` y el beat. Sin el interruptor no se barre ni se envía (las filas `pending` se quedan como están). Es el freno de emergencia. No oculta la casilla ni deja de guardar consentimientos; para eso, `enabled = 0` en el local.

## 9. Otros ajustes

El canal se guarda en `local_reminder_settings.channel`. **En la fase 1 solo existe `email`**: un recordatorio de otro canal no se crea ni se envía (WhatsApp llega en la fase 2); no cambies el canal hasta entonces. Para quitar la franja de silencio:

```sql
SET @local_id = 'ID_DEL_LOCAL';
START TRANSACTION;
DELETE FROM local_reminder_quiet_hours WHERE local_id = @local_id;
SELECT ROW_COUNT() AS filas_borradas;  -- 1 si había franja
COMMIT;
```

## 10. Teléfonos excluidos (que no identifican a un cliente)

Hay teléfonos que no son de un cliente real: de prueba, los que usa el salón al apuntar la cita de un cliente y los de relleno de quien no quiere dar el suyo (`666666666`...). Acumulan cientos de reservas con decenas de nombres. La lista `local_reminder_excluded_phone` (por local, con un motivo en texto libre; migración M6) hace que **un número de la lista equivalga a que no existiera como cliente**:

| Qué | Efecto |
|---|---|
| Despliegue gradual | No cuenta en el universo del porcentaje, no entra en el ranking de frecuencia y no se inscribe (`allow` lo rechaza e informa). En `allowlist` y `percent` no recibe nada, aunque estuviera inscrito. |
| WhatsApp (fase 2) | Nunca recibe WhatsApp. |
| Email en modo `all` | Sigue igual: cada reserva con email y casilla aceptada recibe su recordatorio, como recibe el correo de confirmación. |
| Consentimiento | Se mira **solo por reserva**: no vale la «última decisión del cliente» porque mezclaría a personas distintas. Una reserva que no acepta, no recibe; no es lo mismo que una baja. |
| Bajas | Independientes: la lista no sustituye a `blocked_email`/`blocked_phone` (una baja del email no afecta al teléfono y al revés) y una baja sigue funcionando en estos números. |
| Enlace reserva-cliente | Se mantiene (la reserva sigue enlazada a su `client`, que simplemente no cuenta): quitar el número de la lista lo revierte todo. |
| Al enviar | Se revalida: si añades un número cuando ya había recordatorios pendientes, se omiten (`blocked`) salvo el email en modo `all`. |

```
python scripts/excluded_phones.py add    --local ID_DEL_LOCAL --reason salon --phone "600 00 00 00" --dry-run
python scripts/excluded_phones.py add    --local ID_DEL_LOCAL --reason relleno --file telefonos.txt --yes
python scripts/excluded_phones.py remove --local ID_DEL_LOCAL --phone 666666666 --yes
python scripts/excluded_phones.py list   --local ID_DEL_LOCAL [--show-phones]
```

Los números se guardan normalizados (E.164 sin `+`); uno que no es un móvil utilizable (`000000000`) se guarda con sus dígitos y no cambia nada de por sí. `scripts/reminder_review.py` muestra cuántos hay por local. Cargar los de partida antes de la primera inscripción.

## 11. Si algo no sale

| Síntoma | Qué mirar |
|---|---|
| No se crea ninguna fila | ¿`REMINDER_ENABLED=true` y servicios reiniciados? ¿Fila de ajustes con `enabled=1` y válida (en el log: `Invalid reminder settings for local`)? ¿Hay clientes inscritos (`list`)? ¿La reserva tiene consentimiento aceptado (casilla del frontend desplegada)? ¿El envío ideal ya pasó antes de la marca de activación? |
| Se crean filas pero no salen (`due_now` crece) | Worker de la cola `reminders` parado o sin conexión a Redis (aviso `[overdue]`); local en franja de silencio; sistema o local apagado. |
| `sending_expired` no baja | El worker muere durante el envío (memoria, reinicios). El claim caduca a los `REMINDER_CLAIM_TTL` segundos (600) y el barrido lo rescata (aviso `[recovered]`; si no se rescata, `[sending_expired]`). |
| `abandoned` / `retrying` altos | Proveedores SMTP caídos o sin cuota (log de `mail_local_sender`); plantilla mal subida (el render falla). Avisos `[retrying]` y `[abandoned]`. |
| Un correo duplicado | Solo es posible si el worker murió justo entre el SMTP y marcar `sent` (riesgo conocido y aceptado, ver `helpers/ReminderSender.py`). Dos correos en condiciones normales = abrir bug. |
| `too_late` alto | Reservas hechas con muy poca antelación o `min_minutes` demasiado alto. |
