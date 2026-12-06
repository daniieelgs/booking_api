from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException


class KeyNotInitializedException(ClientKeyException):
    def __init__(self, message='There is no client key in the database yet (run scripts/client_key.py init).'):
        super().__init__(message)
