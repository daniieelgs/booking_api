class BookingStatusChangedException(Exception):
    """La reserva cambió de estado entre que se leyó y que se quiso cambiar (otra petición se adelantó)."""
    def __init__(self, message='The booking status changed in the meantime.'):
        self.message = message
        super().__init__(self.message)
