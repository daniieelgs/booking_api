class InvalidStatsRequestException(Exception):
    """La petición de estadísticas no es válida (fecha, rango demasiado largo, sección o combinación no soportada). Se contesta con 422."""

    def __init__(self, message='The statistics request is not valid.'):
        self.message = message
        super().__init__(self.message)
