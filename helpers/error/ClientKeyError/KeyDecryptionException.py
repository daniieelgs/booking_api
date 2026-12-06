from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException


class KeyDecryptionException(ClientKeyException):
    def __init__(self, message='The stored client key could not be decrypted (wrong CLIENT_KEY_KEK or altered data).'):
        super().__init__(message)
