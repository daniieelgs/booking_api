from helpers.error.ClientKeyError.ClientKeyException import ClientKeyException


class KeyVersionExistsException(ClientKeyException):
    def __init__(self, message='That client key version already exists (another process created it first).'):
        super().__init__(message)
