class DateRangeTooLargeException(Exception):
    """El rango de fechas pedido en una lectura pública supera el máximo permitido."""
    def __init__(self, message='The requested date range is too large.'):
        self.message = message
        super().__init__(self.message)
