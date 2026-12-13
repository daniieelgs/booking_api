"""Caché de la API de estadísticas (#246): Redis, con la versión del almacén en la clave y *single-flight*.

- La clave lleva el local, el tipo de consulta, la petición normalizada y la **versión del almacén** (la marca que sube el ETL): tras una sincronización
  la clave cambia sola y nunca se sirve un dato viejo. `STATS_CACHE_TTL_S` acota además cuánto vive una entrada.
- *Single-flight*: el primero que falla en la caché toma un candado corto (`SET NX EX`) y calcula; los duplicados esperan el resultado hasta
  `STATS_LOCK_WAIT_S` y, si no llega, calculan por su cuenta. Cien peticiones iguales a la vez calculan una.
- Si Redis no está (modo de pruebas) o falla, se calcula sin caché (`BYPASS`): una caída de Redis nunca rompe las estadísticas.
- Ese Redis es el mismo de la cola de emails (`noeviction`): una respuesta por encima de `STATS_CACHE_MAX_BYTES` no se guarda, y un fallo al guardar
  (p. ej. memoria llena) no repite el cálculo. Las entradas viven `STATS_CACHE_TTL_S` como mucho.
"""
import hashlib
import json
import time
from typing import Callable, Optional, Tuple

import redis

import globals as g
from helpers.Database import create_redis_connection

HIT, MISS, BYPASS = 'HIT', 'MISS', 'BYPASS'


def make_key(kind: str, local_id: str, params: dict, version: Optional[str]) -> str:
    digest = hashlib.sha1(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:20]
    return f'stats:{local_id}:{kind}:{version or "none"}:{digest}'


def fetch(kind: str, local_id: str, params: dict, version: Optional[str], compute: Callable[[], dict], uuid=None) -> Tuple[dict, str]:
    """Devuelve `(datos, HIT|MISS|BYPASS)`."""
    ttl = g.STATS_CACHE_TTL_S
    try:
        connection = create_redis_connection() if ttl > 0 else None
    except Exception:  # noqa: BLE001 - sin Redis se calcula igual
        connection = None
    if connection is None:
        return compute(), BYPASS
    key = make_key(kind, local_id, params, version)
    try:
        raw = connection.get(key)
        if raw:
            return json.loads(raw), HIT
        lock = key + ':lock'
        if connection.set(lock, '1', nx=True, ex=g.STATS_LOCK_TTL_S):
            try:
                data = compute()
                _store(connection, key, ttl, data)
                return data, MISS
            finally:
                try:
                    connection.delete(lock)
                except redis.RedisError:
                    pass
        deadline = time.monotonic() + g.STATS_LOCK_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(0.1)
            raw = connection.get(key)
            if raw:
                return json.loads(raw), HIT
            if not connection.exists(lock):  # el que calculaba terminó sin guardar (error o respuesta grande): no se espera más
                break
        return compute(), MISS
    except (redis.RedisError, OSError, ValueError):
        return compute(), BYPASS


def _store(connection, key: str, ttl: int, data: dict) -> None:
    payload = json.dumps(data)
    if len(payload) > g.STATS_CACHE_MAX_BYTES:
        return
    try:
        connection.setex(key, ttl, payload)
    except redis.RedisError:
        pass  # sin sitio o sin Redis: la respuesta ya está calculada, solo se pierde la caché
