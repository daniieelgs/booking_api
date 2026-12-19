# Uptime Kuma: mantenimiento durante paradas planificadas

La disponibilidad de las dos APIs (primaria y secundaria) se vigila con **Uptime Kuma**, que corre en el servidor del secundario. Cada API tiene un monitor que
consulta su `/health`. Si se para una API a propósito (ensayo en STAGING, despliegue, reinicio) y Kuma no lo sabe, la registra como **caída**: baja la
disponibilidad del historial y manda la notificación de «servicio caído». Para evitarlo, antes de parar se declara el monitor **en mantenimiento**: Kuma sigue
comprobando, pero anota el latido como `MAINTENANCE`, no cuenta como caída y no notifica.

Lo hace el agente de despliegue con el MCP **`uptime-kuma`** (`mcp_servers/kuma_server.py`). Kuma no tiene API REST para esto: solo Socket.IO autenticado (el canal
de su interfaz web), que el MCP maneja por dentro.

## Cuándo declarar mantenimiento

| Parada | Monitor (`target`) |
|---|---|
| `scripts/staging.sh up` … `down` (la API pública del secundario deja de responder: [`staging.md`](staging.md)) | `secondary` |
| Despliegue o reinicio de `docker-web-1` / el stack en el primario ([`infrastructure.md`](infrastructure.md)) | `primary` |
| Cualquier otra parada voluntaria de una API (migración con la API parada, mantenimiento de la BD) | la que se pare |

Reinicios de un worker o beat que no paran `/health` no lo necesitan. Un reinicio breve de `docker-web-1` tampoco debería notificar (los monitores
reintentan 1-2 veces con intervalo de 60 s), pero **declararlo es la regla**: no dependas de ese margen.

## Herramientas del MCP

| Herramienta | Qué hace |
|---|---|
| `maintenance_status(target="both")` | Solo lectura. Por monitor: normal o en mantenimiento, último latido (`UP`/`DOWN`/`PENDING`/`MAINTENANCE`) y su ventana. |
| `start_maintenance(target, reason, minutes=60)` | Abre (o prolonga desde ahora) la ventana. `target`: `primary`, `secondary` o `both`. `minutes`: 1 a 240; **la ventana se cierra sola** al cumplirse. `reason`: nota corta visible en Kuma, sin secretos ni datos de clientes. |
| `stop_maintenance(target)` | Cierra la ventana: el monitor vuelve a vigilarse con normalidad. Idempotente. |

## Orden obligatorio

1. **Antes de parar nada**: `start_maintenance(target, "STAGING <rama>", minutes=…)` con margen para toda la parada (STAGING suele llevar bastante más de una hora:
   pon 120–180). Confirma que `maintenance_status` dice «EN MANTENIMIENTO».
2. Para la API y haz el trabajo (`staging.sh up`, despliegue…). Si se alarga, **vuelve a llamar a `start_maintenance`** antes de que caduque: una ventana vencida
   convierte la parada en una caída real, con notificación.
3. **Restablece la API** (`staging.sh down`, `docker restart …`) y espera a que `/health` responda `ok` (`scripts/smoke_test.sh`).
4. **Solo entonces** `stop_maintenance(target)`. Si se cierra con la API aún arrancando, Kuma registra una caída real y notifica.
5. Espera un ciclo del monitor (≈ 60–120 s) y comprueba con `maintenance_status` que el último latido es `UP`. Si sigue en `DOWN`, la API no está bien: trátalo como incidencia.

Si algo se interrumpe a medias (staging a medias, sesión caída), el orden de recuperación es el mismo: restablecer la API, comprobar `/health`, cerrar la ventana. No
hace falta recordarlo: caduca sola, pero entonces el monitor estará ciego hasta ese momento.

## Qué garantiza y qué no

- **Solo toca lo suyo.** Opera únicamente sobre los monitores cuyo nombre coincide con `KUMA_MONITOR_PRIMARY` / `KUMA_MONITOR_SECONDARY` y sobre ventanas cuyo título
  empieza por `[booking-api-ops]` (una por monitor, se reutiliza). Los demás monitores del Kuma (otros servicios del servidor) y las ventanas creadas a mano no se tocan.
  Se niega si el nombre del monitor no existe o aparece repetido.
- **No borra nada** ni pausa monitores: solo abre y cierra ventanas.
- **Fin automático** (estrategia `single`, hasta `KUMA_MAX_MINUTES`, 240 por defecto): un olvido no deja el monitor ciego.
- **Límite conocido: la cuenta es de administrador.** Kuma tiene un único tipo de usuario, sin roles ni tokens acotados (las *API keys* de Kuma solo sirven para
  `/metrics`). La restricción anterior está en el MCP, no en Kuma: quien tenga la contraseña puede hacer cualquier cosa en la interfaz web. Por eso la contraseña vive
  solo en `mcp_servers/.env` (ignorado por git) y nunca en el repo, issues ni logs; el MCP no la devuelve en ningún mensaje.
- Una ventana de mantenimiento **oculta caídas reales** de ese monitor mientras dura. Úsala solo para paradas que provocas tú y ciérrala en cuanto acabes.

## Puesta en marcha (una vez por máquina)

1. `pip install -r mcp_servers/requirements.txt` (necesita `python-socketio` y `websocket-client`; el resto ya lo usa `booking-db`).
2. Añade a `mcp_servers/.env` las variables `KUMA_*` de `mcp_servers/.env.example`: URL de tu Kuma, usuario y contraseña de administrador, y los nombres exactos de los
   monitores. Si Kuma tiene 2FA, el secreto base32 en `KUMA_TOTP_SECRET`.
3. `.mcp.json` ya declara el servidor `uptime-kuma`; actívalo en tu `.claude/settings.local.json` (`enabledMcpjsonServers`) o apruébalo cuando Claude Code lo pregunte.
4. Prueba con `maintenance_status`. Una ventana de prueba de 1 minuto sobre `secondary` y `stop_maintenance` justo después comprueban el ciclo completo.

El MCP solo habla con la interfaz web de Kuma (HTTPS/WebSocket): no entra por SSH en el servidor donde corre.

## Problemas frecuentes

- **`Login rechazado`**: usuario o contraseña distintos de los de la interfaz web, o Kuma limita los intentos (espera un minuto). Con 2FA, falta `KUMA_TOTP_SECRET` o el reloj
  de tu máquina va desfasado más de 30 s.
- **`Esperaba exactamente un monitor llamado …`**: el nombre en Kuma cambió; corrige `KUMA_MONITOR_*` (o renómbralo en Kuma).
- **`No puedo conectar`**: `KUMA_URL` mal escrita o Kuma caído (comprueba desde el navegador). Es un proxy inverso: el MCP usa WebSocket, que el proxy debe dejar pasar
  (si la interfaz web de Kuma funciona, también el MCP).
- **El monitor sigue en `MAINTENANCE` tras cerrar**: es el último latido, anterior al cierre; el siguiente (≤ 60 s) ya es `UP` o `DOWN`.
- **Hay un mantenimiento manual antiguo en Kuma** (por ejemplo uno llamado «Staging»): el MCP no lo usa; puede borrarse desde la interfaz si ya no hace falta.
