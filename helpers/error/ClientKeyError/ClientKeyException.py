class ClientKeyException(Exception):
    """Base de los errores de la clave del cliente. Los mensajes nunca llevan la clave, el teléfono ni el cifrado."""
    def __init__(self, message='Client key error.'):
        self.message = message
        super().__init__(self.message)
