from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException


class KekMissingException(ClientKeyException):
    def __init__(self, message='CLIENT_KEY_KEK is missing or invalid (expected 32 bytes in base64).'):
        super().__init__(message)
