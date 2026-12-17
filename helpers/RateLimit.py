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
from helpers.Database import create_limiter_connection as create_redis_connection  # con timeouts cortos y sin reintentos

_memory: Dict[str, Tuple[int, float]] = {}
_lock = threading.Lock()
_breaker_until = 0.0  # tras un fallo de Redis, los endpoints con `fail_open` se saltan el limitador este tiempo (no esperan a cada petición)
BREAKER_SECONDS = 10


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
    if address.version == 6 and address.ipv4_mapped is not None:  # `::ffff:1.2.3.4` (socket de doble pila) es la IPv4 1.2.3.4, no un /64 compartido por todas
        address = address.ipv4_mapped
    return str(ipaddress.ip_network(f'{address}/64', strict=False)) if address.version == 6 else str(address)


def reset_memory():
    """Solo para tests."""
    global _breaker_until
    with _lock:
        _memory.clear()
        _breaker_until = 0.0


def hit(bucket: str, key: str, limit: int, window_seconds: int, fail_open: bool = False) -> Verdict:
    """`fail_open`: si Redis no responde, deja pasar (con un error en el log) en vez de rechazar. Solo para endpoints autenticados que no envían correo (el buscador de clientes)."""
    global _breaker_until
    name = _digest(bucket, key)
    if fail_open and time.monotonic() < _breaker_until:
        return Verdict(True, 0, unavailable=True)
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
        pipe = redis.pipeline()  # una transacción: la clave nace siempre con su caducidad (si el proceso muere a medias no queda una clave eterna)
        pipe.set(name, 0, ex=window_seconds, nx=True)
        pipe.incr(name)
        pipe.ttl(name)
        _, count, ttl = pipe.execute()
        if ttl is None or ttl < 0:  # una clave sin caducidad (de una versión anterior): se repara
            redis.expire(name, window_seconds)
            ttl = window_seconds
        return Verdict(count <= limit, max(1, int(ttl)) if count > limit else 0)
    except Exception as e:
        if fail_open:
            _breaker_until = time.monotonic() + BREAKER_SECONDS
            log('The rate limiter could not reach Redis; the request is let through.', level='ERROR', event='ratelimit.unavailable_open', error=e)
            return Verdict(True, 0, unavailable=True)
        log('The rate limiter could not reach Redis; the request is refused.', level='ERROR', event='privacy.rate_limit_unavailable', error=e)
        return Verdict(False, 60, unavailable=True)
