class StatsUnavailableException(Exception):
    """El almacén de datos está apagado o no responde. Se contesta con 503."""

    def __init__(self, message='Statistics are not available.'):
        self.message = message
        super().__init__(self.message)
