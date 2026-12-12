"""Saneado de todo lo que se escribe en los logs (#213): ni credenciales ni datos personales en claro.

Módulo puro (sin importar `globals`, que lo usa en `log()`), para poder probarlo y reutilizarlo en el formateador de logs.

Reglas:
- Las cabeceras de autenticación y las cookies **nunca** se registran: solo una lista blanca de cabeceras, y si hay credencial
  se anota únicamente que existe.
- El cuerpo de una petición no se vuelca: se registran los **nombres** de los campos y el tamaño. Los parámetros de la URL
  (`args`) sí se registran, saneados.
- El cuerpo de una respuesta solo se registra si es un error (>= 400), saneado: ahí está el motivo del fallo.
- Red de seguridad (`redact_text`): sobre cualquier mensaje, aunque lo escriba un `log(...)` mal hecho, se enmascaran emails,
  teléfonos, JWT, `Bearer ...` y valores de `password=`/`token=`/`secret=`... También cubre los mensajes de excepción
  (los de SQLAlchemy incluyen los parámetros de la sentencia).
"""
import re
from collections.abc import Mapping

MASK = '***'
MAX_TEXT = 200  # caracteres máximos de un valor suelto en un log
MAX_ITEMS = 30  # elementos máximos de una lista o diccionario en un log
MAX_DEPTH = 6

# Cabeceras que sí se registran. Lo demás (Authorization, Cookie, X-API-Key...) se descarta: lista blanca, no negra.
SAFE_HEADERS = ('content-type', 'content-length', 'host', 'origin', 'user-agent', 'accept')

# El lookbehind hace que solo se intente casar al principio de cada racha de caracteres válidos: sin él, una cadena larga sin `@`
# (base64, un mensaje de excepción enorme) se reescanea desde cada posición y el coste es cuadrático.
_EMAIL_RE = re.compile(r'(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+')
_JWT_RE = re.compile(r'\beyJ[\w\-]{5,}\.[\w\-]{5,}\.[\w\-]*')
_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+')
_SECRET_KV_RE = re.compile(
    r'(?i)\b(pass(?:word|wd)?|secret|token|api[_-]?key|authorization)\b(["\']?\s*[:=]\s*["\']?)(?!\*\*\*)([^\s"\',;&)}\]]+)'
)
# 9-13 dígitos seguidos o separados por espacios/guiones, no pegados a otras palabras ni a una hora (`:`) ni a una IP (`.`).
# No casa con fechas (2026-12-04), horas, IPs ni uuid.
_PHONE_RE = re.compile(r'(?<![\w:.\-])(?!\d{4}-\d{2}-\d{2})(?:\+|00)?\d{2}(?:[ \-]?\d){7,11}(?![\w:])')

# Claves de un diccionario cuyo valor se oculta o enmascara por completo (se miran en minúsculas, por subcadena)
_SECRET_KEY_RE = re.compile(r'pass|secret|token|authorization|cookie|jwt|api[_-]?key|credential')
_EMAIL_KEY_RE = re.compile(r'mail')
_PHONE_KEY_RE = re.compile(r'tlf|phone|telef|mobile|movil')
_NAME_KEY_RE = re.compile(r'(^|_)name$|nombre|surname|apellido')
_FREE_TEXT_KEY_RE = re.compile(r'comment|comentario|^notes?$')


def mask_email(value) -> str:
    """`juan.perez@example.com` -> `j***@example.com` (el dominio se conserva: no identifica a la persona)."""
    local, sep, domain = str(value).rpartition('@')
    if not sep:
        return MASK
    return f'{local[:1]}***@{domain}'


def mask_phone(value) -> str:
    """Deja visibles solo los dos últimos dígitos y los separadores: `+34 600 99 74 03` -> `+** *** ** ** 03`."""
    text = str(value)
    total = sum(c.isdigit() for c in text)
    keep = 2 if total > 4 else 0
    seen = 0
    out = []
    for c in text:
        if c.isdigit():
            seen += 1
            out.append(c if seen > total - keep else '*')
        else:
            out.append(c)
    return ''.join(out)


def mask_name(value) -> str:
    text = str(value)
    return f'{text[:1]}***' if text else MASK


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else f'{text[:limit]}...[+{len(text) - limit}]'


def redact_text(text) -> str:
    """Red de seguridad sobre un texto libre: enmascara emails, teléfonos y credenciales que aparezcan en él."""
    if text is None:
        return text
    text = str(text)
    text = _JWT_RE.sub(MASK, text)
    text = _BEARER_RE.sub(f'Bearer {MASK}', text)
    text = _SECRET_KV_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}{MASK}', text)
    text = _EMAIL_RE.sub(lambda m: mask_email(m.group(0)), text)
    text = _PHONE_RE.sub(lambda m: mask_phone(m.group(0)), text)
    return text


def _sanitize_value(key, value):
    """Sanea un valor suelto según el nombre de su clave."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    k = str(key or '').lower()
    if k and _SECRET_KEY_RE.search(k):
        return MASK
    if k and _FREE_TEXT_KEY_RE.search(k):
        return MASK
    if isinstance(value, bytes):
        return f'<{len(value)} bytes>'
    text = str(value)
    if k and _EMAIL_KEY_RE.search(k):
        return mask_email(text)
    if k and _PHONE_KEY_RE.search(k):
        return mask_phone(text)
    if k and _NAME_KEY_RE.search(k):
        return mask_name(text)
    return _clip(redact_text(text))


def sanitize_data(obj, key=None, _depth=0):
    """Copia saneada de un valor JSON (dict, lista, escalar) apta para un log: claves sensibles ocultas, texto redactado,
    tamaño y profundidad acotados."""
    if _depth > MAX_DEPTH:
        return '...'
    if hasattr(obj, 'lists') and callable(obj.lists):  # MultiDict de werkzeug (args, form)
        obj = {k: (v[0] if len(v) == 1 else v) for k, v in obj.lists()}
    if isinstance(obj, Mapping):
        items = list(obj.items())
        out = {str(k): sanitize_data(v, key=k, _depth=_depth + 1) for k, v in items[:MAX_ITEMS]}
        if len(items) > MAX_ITEMS:
            out['...'] = f'+{len(items) - MAX_ITEMS} más'
        return out
    if isinstance(obj, (list, tuple, set)):
        seq = list(obj)
        out = [sanitize_data(v, key=key, _depth=_depth + 1) for v in seq[:MAX_ITEMS]]
        if len(seq) > MAX_ITEMS:
            out.append(f'...+{len(seq) - MAX_ITEMS} más')
        return out
    return _sanitize_value(key, obj)


def safe_headers(headers) -> dict:
    """Solo las cabeceras de la lista blanca. Authorization, Cookie y demás no salen nunca."""
    if headers is None:
        return {}
    out = {}
    for name, value in headers.items():
        if name.lower() in SAFE_HEADERS:
            out[name] = _clip(redact_text(value), 120)
    return out


def describe_request(request) -> dict:
    """Resumen de una petición HTTP sin valores del cuerpo: cabeceras seguras, si trae credencial, parámetros saneados y
    los nombres (no los valores) de los campos del JSON, del formulario y de los ficheros."""
    data = {
        'headers': safe_headers(request.headers),
        'auth': 'present' if request.headers.get('Authorization') else 'none',
        'args': sanitize_data(request.args),
    }

    body = request.get_json(silent=True) if request.is_json else None
    if isinstance(body, dict):
        data['json_fields'] = sorted(str(k) for k in body)[:MAX_ITEMS]
    elif isinstance(body, list):
        data['json_fields'] = f'list[{len(body)}]'

    if request.form:
        data['form_fields'] = sorted(request.form.keys())[:MAX_ITEMS]
    if request.files:
        data['files'] = sorted(request.files.keys())[:MAX_ITEMS]
    if request.content_length is not None:
        data['size'] = request.content_length
    return data


def describe_response(response) -> dict:
    """Resumen de una respuesta: tipo y tamaño siempre; el cuerpo, saneado, solo si es un error (>= 400)."""
    data = {'headers': {'Content-Type': response.content_type, 'Content-Length': response.content_length}}
    if response.status_code >= 400:
        if response.is_json:
            data['error'] = sanitize_data(response.get_json(silent=True))
        elif not response.direct_passthrough:
            data['error'] = _clip(redact_text(response.get_data(as_text=True)))
    return data
