"""Datos ocultos a medias en el informe de acceso (#223).

El informe público se envía al correo verificado, pero el teléfono que figura en una reserva puede ser de otra persona (alguien reservó con ese correo), y los correos
de otras reservas con el mismo teléfono son de terceros. Por eso: los teléfonos salen parcialmente ocultos y los correos ajenos, también. En los dos casos **el número de
asteriscos es fijo** (`MASK`): la longitud real no se revela.
"""
from typing import Optional

from helpers.PhoneHelper import normalize_phone

MASK = '*' * 5
_SPAIN = '34'
_SPAIN_MOBILE_LENGTH = 11  # 34 + 9 dígitos


def mask_email(email) -> str:
    """`m*****a@example.com`: primer y último carácter de lo que hay antes de la `@` y el dominio entero. Si esa parte tiene 3 caracteres o menos, solo el primero:
    con el primero y el último se vería casi toda la dirección."""
    text = (email or '').strip()
    local, at, domain = text.rpartition('@')
    if not at or not local:
        return MASK
    shown = f'{local[0]}{MASK}{local[-1]}' if len(local) > 3 else f'{local[0]}{MASK}'
    return f'{shown}@{domain}'


def mask_phone(raw) -> Optional[str]:
    """`6*****22`: primer dígito (del número nacional, sin el prefijo de España) y los dos últimos."""
    if raw is None or str(raw).strip() == '':
        return None
    digits = normalize_phone(raw) or ''.join(c for c in str(raw) if c.isdigit())
    if len(digits) == _SPAIN_MOBILE_LENGTH and digits.startswith(_SPAIN):
        digits = digits[len(_SPAIN):]
    if len(digits) < 4:
        return MASK
    return f'{digits[0]}{MASK}{digits[-2:]}'
