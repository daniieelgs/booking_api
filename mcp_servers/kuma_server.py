"""
MCP server para declarar ventanas de mantenimiento en Uptime Kuma (v2).

Sirve para que el agente de despliegue marque la API primaria o secundaria como "en mantenimiento" mientras
la pausa a propósito (STAGING en el secundario, despliegue en el primario). Así Uptime Kuma no la registra
como caída: no cuenta en el historial de disponibilidad y no envía la notificación de servicio caído.

Uptime Kuma no tiene API REST para esto: solo Socket.IO autenticado (el mismo canal que usa su interfaz web).
Este servidor entra con usuario y contraseña, hace una operación y se desconecta (una sesión por llamada).

Límites de seguridad (la cuenta de Kuma es de administrador y Kuma no tiene roles, así que se restringe aquí):
  - Solo toca los monitores cuyo nombre es KUMA_MONITOR_PRIMARY / KUMA_MONITOR_SECONDARY.
  - Solo crea o modifica ventanas de mantenimiento cuyo título empieza por "[booking-api-ops]".
  - Toda ventana tiene fin automático (estrategia `single`, máximo KUMA_MAX_MINUTES): si el agente se olvida
    de cerrarla, no deja el monitor ciego para siempre.
  - No borra nada ni pausa/borra monitores.

Variables de entorno (ver mcp_servers/.env.example; el fichero real, mcp_servers/.env, está en .gitignore):
  KUMA_URL, KUMA_USERNAME, KUMA_PASSWORD, KUMA_TOTP_SECRET (opcional, solo si Kuma tiene 2FA),
  KUMA_MONITOR_PRIMARY, KUMA_MONITOR_SECONDARY, KUMA_MAX_MINUTES, KUMA_TIMEOUT.

Uso:
  python mcp_servers/kuma_server.py
"""

import base64
import hashlib
import hmac
import os
import struct
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import socketio
from mcp.server.mcpserver import MCPServer

try:
    from dotenv import load_dotenv
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.isfile(env_path):
        load_dotenv(env_path)
except ImportError:
    pass

KUMA_URL = os.environ.get("KUMA_URL", "").rstrip("/")
KUMA_USERNAME = os.environ.get("KUMA_USERNAME", "")
KUMA_PASSWORD = os.environ.get("KUMA_PASSWORD", "")
KUMA_TOTP_SECRET = os.environ.get("KUMA_TOTP_SECRET", "").replace(" ", "")
KUMA_TIMEOUT = float(os.environ.get("KUMA_TIMEOUT", "20"))
KUMA_MAX_MINUTES = int(os.environ.get("KUMA_MAX_MINUTES", "240"))
DEFAULT_MINUTES = 60

TARGETS = {
    "primary": os.environ.get("KUMA_MONITOR_PRIMARY", "Booking API Primary"),
    "secondary": os.environ.get("KUMA_MONITOR_SECONDARY", "Booking API Secondary"),
}
TITLE_PREFIX = "[booking-api-ops]"

HEARTBEAT_STATUS = {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINTENANCE"}


class KumaError(Exception):
    """Error de Uptime Kuma o de configuración, con un mensaje apto para devolver al agente."""


def _title(target: str) -> str:
    return f"{TITLE_PREFIX} {target}"


def _totp(secret: str, at: float | None = None) -> str:
    """Código TOTP de 6 dígitos (RFC 6238, SHA-1, 30 s) sin dependencias externas."""
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    counter = int((time.time() if at is None else at) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


class KumaSession:
    """Una conexión autenticada a Uptime Kuma. Úsala con `with _session() as kuma`."""

    def __init__(self):
        self.sio = socketio.Client(reconnection=False, request_timeout=KUMA_TIMEOUT)
        self._monitors: dict = {}
        self._maintenances: dict = {}
        self._monitors_ready = threading.Event()
        self._maintenances_ready = threading.Event()
        self.sio.on("monitorList", self._on_monitor_list)
        self.sio.on("maintenanceList", self._on_maintenance_list)

    # -- eventos que Kuma empuja tras el login y tras cada cambio -----------------------------------------------------
    def _on_monitor_list(self, data):
        self._monitors = data or {}
        self._monitors_ready.set()

    def _on_maintenance_list(self, data):
        self._maintenances = data or {}
        self._maintenances_ready.set()

    # -- conexión ------------------------------------------------------------------------------------------------------
    def connect(self):
        if not KUMA_URL or not KUMA_USERNAME or not KUMA_PASSWORD:
            raise KumaError("Faltan KUMA_URL/KUMA_USERNAME/KUMA_PASSWORD (crea mcp_servers/.env a partir de mcp_servers/.env.example).")
        try:
            self.sio.connect(KUMA_URL, transports=["websocket"], wait_timeout=KUMA_TIMEOUT)
        except Exception as e:  # noqa: BLE001 - cualquier fallo de red se reduce a un mensaje claro
            raise KumaError(f"No puedo conectar con Uptime Kuma en {KUMA_URL}: {type(e).__name__}") from None
        data = {"username": KUMA_USERNAME, "password": KUMA_PASSWORD}
        if KUMA_TOTP_SECRET:
            data["token"] = _totp(KUMA_TOTP_SECRET)
        res = self.sio.call("login", data, timeout=KUMA_TIMEOUT)
        if res and res.get("tokenRequired"):
            raise KumaError("Uptime Kuma pide 2FA: define KUMA_TOTP_SECRET (el secreto en base32 del 2FA).")
        if not res or not res.get("ok"):
            # No se devuelve res['msg'] tal cual por si algún día incluyera datos de la cuenta.
            raise KumaError("Login rechazado por Uptime Kuma (usuario o contraseña incorrectos, o demasiados intentos).")
        if not self._monitors_ready.wait(KUMA_TIMEOUT) or not self._maintenances_ready.wait(KUMA_TIMEOUT):
            raise KumaError("Uptime Kuma no envió la lista de monitores/mantenimientos a tiempo.")

    def close(self):
        try:
            self.sio.disconnect()
        except Exception:  # noqa: BLE001
            pass

    def _emit(self, event: str, *args):
        """Emite un evento con varios argumentos posicionales (una tupla se expande en python-socketio) y espera el `callback` de Kuma."""
        done = threading.Event()
        out: dict = {}

        def cb(res):
            out["res"] = res
            done.set()

        self.sio.emit(event, tuple(args) if args else None, callback=cb)
        if not done.wait(KUMA_TIMEOUT):
            raise KumaError(f"Uptime Kuma no respondió a `{event}` a tiempo.")
        res = out["res"]
        if not isinstance(res, dict) or not res.get("ok"):
            msg = res.get("msg") if isinstance(res, dict) else None
            raise KumaError(f"Uptime Kuma rechazó `{event}`: {msg or 'sin detalle'}")
        return res

    # -- lectura -------------------------------------------------------------------------------------------------------
    def monitor_for(self, target: str) -> dict:
        """El único monitor cuyo nombre coincide con el objetivo; se niega si no existe o hay varios."""
        name = TARGETS[target]
        found = [m for m in self._monitors.values() if m.get("name") == name]
        if len(found) != 1:
            raise KumaError(f"Esperaba exactamente un monitor llamado «{name}» y hay {len(found)} (ajusta KUMA_MONITOR_{target.upper()}).")
        return found[0]

    def managed_window(self, target: str) -> dict | None:
        found = [m for m in self._maintenances.values() if m.get("title") == _title(target)]
        if len(found) > 1:
            raise KumaError(f"Hay {len(found)} mantenimientos llamados «{_title(target)}»: borra los duplicados a mano en Uptime Kuma.")
        return found[0] if found else None

    def last_beat(self, monitor_id: int) -> dict | None:
        res = self._emit("getMonitorBeats", monitor_id, 1)
        beats = res.get("data") or []
        return beats[-1] if beats else None

    def refresh_maintenances(self):
        self._maintenances_ready.clear()
        self._emit("getMaintenanceList")
        if not self._maintenances_ready.wait(KUMA_TIMEOUT):
            raise KumaError("Uptime Kuma no refrescó la lista de mantenimientos.")

    def refresh_monitors(self):
        self._monitors_ready.clear()
        self._emit("getMonitorList")
        if not self._monitors_ready.wait(KUMA_TIMEOUT):
            raise KumaError("Uptime Kuma no refrescó la lista de monitores.")

    # -- escritura (solo ventanas gestionadas) -------------------------------------------------------------------------
    def open_window(self, target: str, minutes: int, reason: str) -> dict:
        monitor = self.monitor_for(target)
        now = datetime.now(timezone.utc)
        payload = {
            "title": _title(target),
            "description": reason,
            "strategy": "single",
            "active": True,
            "intervalDay": 1,
            "dateRange": [
                now.strftime("%Y-%m-%d %H:%M:%S"),
                (now + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"),
            ],
            "timeRange": [{"hours": 2, "minutes": 0}, {"hours": 3, "minutes": 0}],
            "weekdays": [],
            "daysOfMonth": [],
            "timezoneOption": "UTC",
        }
        window = self.managed_window(target)
        if window:
            payload["id"] = window["id"]
            self._emit("editMaintenance", payload)
            maintenance_id = window["id"]
        else:
            maintenance_id = self._emit("addMaintenance", payload)["maintenanceID"]
        # Vincula SOLO el monitor del objetivo (sustituye cualquier enlace previo de esta ventana gestionada).
        self._emit("addMonitorMaintenance", maintenance_id, [{"id": monitor["id"]}])
        self._emit("resumeMaintenance", maintenance_id)
        self.refresh_maintenances()
        self.refresh_monitors()
        return self._maintenances.get(str(maintenance_id)) or self._maintenances.get(maintenance_id) or {}

    def close_window(self, target: str) -> bool:
        window = self.managed_window(target)
        if not window or window.get("status") == "inactive":
            return False
        self._emit("pauseMaintenance", window["id"])
        self.refresh_maintenances()
        self.refresh_monitors()
        return True


@contextmanager
def _session():
    kuma = KumaSession()
    try:
        kuma.connect()
        yield kuma
    finally:
        kuma.close()


def _targets(target: str) -> list[str]:
    target = (target or "").strip().lower()
    if target == "both":
        return ["primary", "secondary"]
    if target in TARGETS:
        return [target]
    raise KumaError("target debe ser «primary», «secondary» o «both».")


def _describe(kuma: KumaSession, target: str) -> str:
    monitor = kuma.monitor_for(target)
    window = kuma.managed_window(target)
    beat = kuma.last_beat(monitor["id"])
    beat_txt = "sin latidos en la última hora"
    if beat:
        beat_txt = f"{HEARTBEAT_STATUS.get(beat.get('status'), beat.get('status'))} a las {beat.get('time')} UTC"
    if window:
        win_txt = f"ventana «{window['title']}»: {window.get('status')} (fin {window.get('dateRange', [None, None])[1]} UTC)"
    else:
        win_txt = "sin ventana gestionada"
    maint = "EN MANTENIMIENTO" if monitor.get("maintenance") else "normal"
    return f"{target}: monitor «{monitor['name']}» (id {monitor['id']}) {maint}; último latido: {beat_txt}; {win_txt}"


mcp = MCPServer(
    "uptime-kuma",
    instructions=(
        "Uptime Kuma maintenance windows for the Booking API monitors (primary / secondary). "
        "Call `start_maintenance` BEFORE you stop an API on purpose (STAGING on the secondary, a production deploy on the primary) "
        "so Kuma does not record downtime nor send a 'service down' notification. "
        "Call `stop_maintenance` AFTER the API is back and `/health` answers, then confirm with `maintenance_status` that the monitor is UP again. "
        "Windows expire by themselves after `minutes` (max 240) even if you forget to close them."
    ),
)


@mcp.tool()
def maintenance_status(target: str = "both") -> str:
    """Show the state of the Booking API monitors in Uptime Kuma: normal or in maintenance, last heartbeat, managed window.

    target: "primary", "secondary" or "both" (default). Read-only.
    """
    try:
        with _session() as kuma:
            return "\n".join(_describe(kuma, t) for t in _targets(target))
    except KumaError as e:
        return f"ERROR: {e}"


@mcp.tool()
def start_maintenance(target: str, reason: str, minutes: int = DEFAULT_MINUTES) -> str:
    """Put a Booking API monitor in maintenance so a planned stop is not recorded as downtime or notified.

    Call it BEFORE stopping the API. If a window already exists it is reopened/extended from now.
    target: "primary", "secondary" or "both". reason: short note shown in Kuma (e.g. "STAGING v1.5.0"; no secrets, no customer data).
    minutes: auto-expiry, 1..KUMA_MAX_MINUTES (default 60). Only the matching monitors are touched.
    """
    try:
        if not 1 <= minutes <= KUMA_MAX_MINUTES:
            raise KumaError(f"minutes debe estar entre 1 y {KUMA_MAX_MINUTES}.")
        reason = (reason or "").strip()[:200] or "mantenimiento planificado"
        targets = _targets(target)
        with _session() as kuma:
            for t in targets:
                kuma.open_window(t, minutes, reason)
            return "OK. " + " | ".join(_describe(kuma, t) for t in targets)
    except KumaError as e:
        return f"ERROR: {e}"


@mcp.tool()
def stop_maintenance(target: str) -> str:
    """End the maintenance window of a Booking API monitor (it goes back to normal monitoring).

    Call it AFTER the API is back up and /health answers; otherwise Kuma records a real DOWN and notifies.
    target: "primary", "secondary" or "both". Idempotent: nothing to do if there is no active window.
    """
    try:
        targets = _targets(target)
        with _session() as kuma:
            closed = [t for t in targets if kuma.close_window(t)]
            note = f"Ventanas cerradas: {', '.join(closed) or 'ninguna (no había ninguna abierta)'}. "
            return "OK. " + note + " | ".join(_describe(kuma, t) for t in targets)
    except KumaError as e:
        return f"ERROR: {e}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
