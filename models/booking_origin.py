from db import db

# Quién creó la reserva (#248). Catálogo cerrado (como `status`): la clave es el propio código, sin NULL en `booking`.
ORIGIN_WEB = 'W'  # el cliente, desde la web pública (valor por defecto de todas las reservas)
ORIGIN_WORKER = 'S'  # un peluquero, desde el backoffice (su id va en `booking_staff_creation`)
ORIGIN_OWNER = 'O'  # la dueña del local, desde el backoffice
ORIGIN_ADMIN = 'A'  # el administrador del sistema (`POST /booking/admin`)
BOOKING_ORIGINS = {
    ORIGIN_WEB: 'Cliente desde la web pública',
    ORIGIN_WORKER: 'Peluquero desde el backoffice',
    ORIGIN_OWNER: 'Dueña del local desde el backoffice',
    ORIGIN_ADMIN: 'Administrador del sistema',
}


class BookingOriginModel(db.Model):
    """Catálogo de orígenes de una reserva (ver `BOOKING_ORIGINS`)."""
    __tablename__ = 'booking_origin'

    code = db.Column(db.String(1), primary_key=True)
    description = db.Column(db.String(60), nullable=False)
