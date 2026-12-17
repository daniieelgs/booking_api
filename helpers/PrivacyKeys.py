"""Claves y comparaciones de identidad de las solicitudes de privacidad (#223, #224). Módulo sin dependencias pesadas, para que lo usen tanto `helpers/Privacy.py`
como el control de bajas de los recordatorios sin importarse en círculo."""
import hashlib
import hmac

import globals as g

PSEUDONYM_PREFIX = 'hmac:'  # un valor así en `blocked_email.email_norm` o `blocked_phone.phone_norm` es una baja seudonimizada (un correo real nunca lo lleva: no tiene `@`)

_ASCII_LOWER = {ord(c): ord(c.lower()) for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'}


class PrivacyConfigError(Exception):
    """Falta `PRIVACY_HMAC_KEY` o `PRIVACY_PAGE_URL`: no se registra ni se envía nada."""


def fold_email(raw) -> str:
    """Quita espacios y pasa a minúsculas **solo las letras ASCII**. No usa `str.lower()`: este pasa a ASCII algunos caracteres que no lo son (el signo Kelvin `K` da
    `k`), y con ellos se podría hacer pasar un correo por otro. La igualdad con esta función es la prueba de identidad, nunca la colación de la BD."""
    return (raw or '').strip().translate(_ASCII_LOWER)


def identifier_hmac(local_id: str, channel: str, value: str) -> str:
    """HMAC-SHA256 del identificador acotado al local y al canal. Es lo único del identificador que se guarda."""
    if not g.PRIVACY_HMAC_KEY:
        raise PrivacyConfigError('PRIVACY_HMAC_KEY no está configurada.')
    message = f'{local_id}{channel}{value}'.encode('utf-8')
    return hmac.new(g.PRIVACY_HMAC_KEY.encode('utf-8'), message, hashlib.sha256).hexdigest()


def pseudonym(local_id: str, channel: str, value: str) -> str:
    """Lo que queda de una baja de recordatorios cuando se suprime a su titular: `hmac:<64 hex>` (69 caracteres). Permite seguir respetando la baja sin guardar el dato."""
    return PSEUDONYM_PREFIX + identifier_hmac(local_id, channel, value)
