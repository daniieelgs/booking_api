"""Normalización de teléfonos (función pura, sin BD).

`normalize_phone` devuelve el teléfono en E.164 sin `+` ni separadores (`34600000000`) o `None` si no es utilizable.
Es la clave de identidad del `client` de un local y la usan el relleno de clientes (F1.3) y el consentimiento de la
reserva (F1.4), así que las dos rutas llegan al mismo valor para el mismo teléfono.

Reglas:
- Se quitan espacios, guiones, puntos y paréntesis; cualquier otro carácter que no sea un dígito invalida el número.
- `+` o `00` al inicio marcan un número internacional; sin ellos, solo se acepta un móvil español nacional
  (9 dígitos que empiezan por 6 o 7), al que se antepone el prefijo 34. También se acepta el prefijo `34` sin `+`
  cuando va seguido de un móvil español completo.
- Los números `+34` deben ser móviles (6 o 7 + 8 dígitos): un fijo no sirve para WhatsApp ni identifica bien a la
  persona. Los demás países solo se validan en longitud (8 a 15 dígitos, sin 0 inicial), porque no hay una
  librería de numeración en el proyecto.
"""
import re
from typing import Optional

DEFAULT_COUNTRY_CODE = '34'
MAX_LENGTH = 15  # máximo de E.164; la columna `client.phone_norm` admite 20

_SEPARATORS = re.compile(r'[\s\-.()]')
_SPANISH_MOBILE = re.compile(r'[67]\d{8}')


def normalize_phone(raw) -> Optional[str]:
    """Teléfono normalizado (E.164 sin `+`) o `None` si no hay un móvil utilizable."""
    if raw is None:
        return None
    text = _SEPARATORS.sub('', str(raw))
    international = False
    if text.startswith('+'):
        text, international = text[1:], True
    elif text.startswith('00'):
        text, international = text[2:], True
    if not (text.isascii() and text.isdigit()):
        return None

    if not international:
        if _SPANISH_MOBILE.fullmatch(text):
            return DEFAULT_COUNTRY_CODE + text
        if text.startswith(DEFAULT_COUNTRY_CODE) and _SPANISH_MOBILE.fullmatch(text[len(DEFAULT_COUNTRY_CODE):]):
            return text
        return None

    if not 8 <= len(text) <= MAX_LENGTH or text.startswith('0'):
        return None
    if text.startswith(DEFAULT_COUNTRY_CODE) and not _SPANISH_MOBILE.fullmatch(text[len(DEFAULT_COUNTRY_CODE):]):
        return None
    return text
