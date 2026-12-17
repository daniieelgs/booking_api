"""Limitador de peticiones por ventana fija sobre Redis (#204): los endpoints de privacidad, el buscador de clientes, `/stats` y `helpers/RequestLimits.py`.

`hit(bucket, key, limit, window_seconds)` cuenta una petición y dice si se pasó el límite. La clave se guarda con un HMAC, nunca con la IP ni el correo en claro
más allá de la ventana. Si Redis falla, **se rechaza** (falla cerrado): estos endpoints envían correos, así que sin límite serían un cañón de correo contra un tercero.
En modo de pruebas sin Redis (`REDIS_TEST_MODE`) se usa un contador en memoria del proceso.
"""
import hashlib
import ipaddress
import threading
import time
from dataclasses import dataclass
from typing import Dict, Tuple

from globals import is_redis_test_mode, log
from helpers.Database import create_redis_connection

_memory: Dict[str, Tuple[int, float]] = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: int = 0
    unavailable: bool = False  # Redis no respondió: se trata como rechazo


def _digest(bucket: str, key: str) -> str:
    return f'ratelimit:{bucket}:{hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]}'


def ip_key(ip):
    """IPv4 tal cual; IPv6 agrupada por /64 (un atacante con un bloque /64 tiene miles de millones de direcciones)."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip or '-'
    return str(ipaddress.ip_network(f'{address}/64', strict=False)) if address.version == 6 else str(address)


def reset_memory():
    """Solo para tests."""
    with _lock:
        _memory.clear()


def hit(bucket: str, key: str, limit: int, window_seconds: int, fail_open: bool = False) -> Verdict:
    """`fail_open`: si Redis no responde, deja pasar (con un error en el log) en vez de rechazar. Solo para endpoints autenticados que no envían correo (el buscador de clientes)."""
    name = _digest(bucket, key)
    if is_redis_test_mode():
        now = time.time()
        with _lock:
            count, expires = _memory.get(name, (0, now + window_seconds))
            if expires <= now:
                count, expires = 0, now + window_seconds
            count += 1
            _memory[name] = (count, expires)
        return Verdict(count <= limit, max(1, int(expires - now)) if count > limit else 0)
    try:
        redis = create_redis_connection()
        pipe = redis.pipeline()
        pipe.incr(name)
        pipe.ttl(name)
        count, ttl = pipe.execute()
        if ttl is None or ttl < 0:  # primera petición de la ventana (o una clave sin caducidad: se repara)
            redis.expire(name, window_seconds)
            ttl = window_seconds
        return Verdict(count <= limit, max(1, int(ttl)) if count > limit else 0)
    except Exception as e:
        if fail_open:
            log('The rate limiter could not reach Redis; the request is let through.', level='ERROR', event='ratelimit.unavailable_open', error=e)
            return Verdict(True, 0, unavailable=True)
        log('The rate limiter could not reach Redis; the request is refused.', level='ERROR', event='privacy.rate_limit_unavailable', error=e)
        return Verdict(False, 60, unavailable=True)
