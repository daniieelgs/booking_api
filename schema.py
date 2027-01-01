from marshmallow import Schema, ValidationError, fields, validate, pre_load, post_dump, missing

from marshmallow import Schema, fields
from email_validator import validate_email, EmailNotValidError

from globals import MIN_TIMEOUT_CONFIRM_BOOKING, TIMEOUT_CONFIRM_BOOKING
from helpers.security import decrypt_str, encrypt_str, requestIsOwner

class SmtpSettingsSchema(Schema):
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    host = fields.Str(required=True, validate=validate.Length(min=3, max=100))
    port = fields.Int(required=True, validate=validate.Range(min=0, max=65535))
    user = fields.Str(required=True, validate=validate.Length(min=3, max=100))
    mail = fields.Str(required=True, validate=validate.Email())
    password = fields.Str(required=True)
    priority = fields.Int(required=True, validate=validate.Range(min=0))
    send_per_day = fields.Int(required=False, load_default=0, validate=validate.Range(min=0))
    send_per_month = fields.Int(required=False, load_default=0, validate=validate.Range(min=0))
    max_send_per_day = fields.Int(required=False)
    max_send_per_month = fields.Int(required=False)
    reset_send_per_day = fields.DateTime(required=False)
    reset_send_per_month = fields.DateTime(required=False)
    
    @pre_load
    def encrypt_password_load(self, in_data, **kwargs):
        if 'password' in in_data:
            in_data['password'] = encrypt_str(in_data['password'])
        return in_data

    @post_dump
    def decrypt_password_dump(self, data, **kwargs):
        if 'password' in data:
            data['password'] = decrypt_str(data['password'])
        return data
    
class SmtpSettingsPatchSchema(Schema):
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    new_name = fields.Str(required=False, validate=validate.Length(min=3, max=45))
    remove = fields.Bool(required=False)
    host = fields.Str(required=False, validate=validate.Length(min=3, max=100))
    port = fields.Int(required=False, validate=validate.Range(min=0, max=65535))
    user = fields.Str(required=False, validate=validate.Length(min=3, max=100))
    mail = fields.Str(required=False, validate=validate.Email())
    password = fields.Str(required=False)
    priority = fields.Int(required=False, validate=validate.Range(min=0))
    send_per_day = fields.Int(required=False, validate=validate.Range(min=0))
    send_per_month = fields.Int(required=False, validate=validate.Range(min=0))
    max_send_per_day = fields.Int(required=False, allow_none=True)
    max_send_per_month = fields.Int(required=False, allow_none=True)
    reset_send_per_day = fields.DateTime(required=False, allow_none=True)
    reset_send_per_month = fields.DateTime(required=False, allow_none=True)
    
    @pre_load
    def encrypt_password_load(self, in_data, **kwargs):
        if 'password' in in_data:
            in_data['password'] = encrypt_str(in_data['password'])
        return in_data

    @post_dump
    def decrypt_password_dump(self, data, **kwargs):
        if 'password' in data:
            data['password'] = decrypt_str(data['password'])
        return data

    
class PublicSettingsSchema(Schema):
    website = fields.Str(required=False, validate=validate.URL())
    instagram = fields.Str(required=False, validate=validate.URL())
    facebook = fields.Str(required=False, validate=validate.URL())
    twitter = fields.Str(required=False, validate=validate.URL())
    whatsapp = fields.Str(required=False, validate=validate.URL())
    linkedin = fields.Str(required=False, validate=validate.URL())
    tiktok = fields.Str(required=False, validate=validate.URL())
    maps = fields.Str(required=False, validate=validate.URL())
    email_contact = fields.Str(required=False, validate=validate.Email())
    phone_contact = fields.Str(required=False, validate=validate.Length(min=9, max=13))
    email_support = fields.Str(required=False, validate=validate.Email())
def _privacy_page_url(value):
    """URL de la página de privacidad del local (#297): `https` (el enlace del correo lleva un secreto) y sin `#` (el backend añade el fragmento con el token)."""
    validate.URL(schemes={'https'})(value)
    if '#' in value:
        raise ValidationError('La URL no debe llevar fragmento (#): el backend lo añade.')

class _LocalSettingsSchema(PublicSettingsSchema):
    domain = fields.Str(required=False, validate=validate.Length(min=0, max=100))
    confirmation_link = fields.Str(required=False, validate=validate.URL())
    cancel_link = fields.Str(required=False, validate=validate.URL())
    update_link = fields.Str(required=False, validate=validate.URL())
    privacy_access_url = fields.Str(required=False, allow_none=True, validate=_privacy_page_url)
    privacy_erasure_url = fields.Str(required=False, allow_none=True, validate=_privacy_page_url)
    booking_timeout = fields.Int(required=False, load_default=TIMEOUT_CONFIRM_BOOKING, validate=validate.Range(min=-1), allow_none=True)
class LocalSettingsSchema(_LocalSettingsSchema):
    smtp_settings = fields.Nested(SmtpSettingsSchema, many=True, required=False)

class LocalSettingsPatchSchema(_LocalSettingsSchema):
    booking_timeout = fields.Int(required=False, validate=validate.Range(min=-1), allow_none=True)
    smtp_settings = fields.Nested(SmtpSettingsPatchSchema, many=True, required=False)

class PublicLocalSchema(Schema):
    id = fields.Str(required=True, dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    description = fields.Str()
    address = fields.Str()
    postal_code = fields.Str()
    village = fields.Str()
    province = fields.Str()
    local_settings = fields.Nested(PublicSettingsSchema, required=False)
    location = fields.Str(required=True)

class LocalSchema(PublicLocalSchema):
    tlf = fields.Str(required=True, validate=validate.Length(min=9, max=13))
    email = fields.Str(required=True, validate=validate.Email())
    password = fields.Str(required=False, load_only=True)
    password_generated = fields.Str(required=False, dump_only=True)
    local_settings = fields.Nested(LocalSettingsSchema, required=False)
    uuid_log = fields.Str(required=False, dump_only=True)
    datetime_created = fields.DateTime(required=True, dump_only=True)
    datetime_updated = fields.DateTime(required=True, dump_only=True)
    
class LocalPatchSchema(Schema):
    name = fields.Str(required=False, validate=validate.Length(min=3, max=45))
    tlf = fields.Str(required=False, validate=validate.Length(min=9, max=13))
    email = fields.Str(required=False, validate=validate.Email())
    description = fields.Str()
    address = fields.Str()
    postal_code = fields.Str()
    village = fields.Str()
    province = fields.Str()
    location = fields.Str(required=False)
    password = fields.Str(required=False, load_only=True)
    local_settings = fields.Nested(LocalSettingsPatchSchema, required=False)
    datetime_created = fields.DateTime(required=False, dump_only=True)
    datetime_updated = fields.DateTime(required=False, dump_only=True)
  
class LocalWarningSchema(Schema):
    local = fields.Nested(LocalSchema, required=False, dump_only=True)
    warnings = fields.List(fields.Str(), required=False, dump_only=True)
    
class ListSchema(Schema):
    total = fields.Int(required=True, dump_only=True)
    
class LocalListSchema(ListSchema):
    locals = fields.Nested(LocalSchema, many=True, dump_only=True)
    
class LocalTokensSchema(Schema):
    access_token = fields.Str(required=False, dump_only=True)
    refresh_token = fields.Str(required=False, dump_only=True)
    local = fields.Nested(LocalSchema(), dump_only=True)
    role = fields.Str(required=False, dump_only=True, metadata={'description': "Rol de la sesión: 'L' dueña del local, 'W' peluquero. Solo en el login."})
    worker_id = fields.Int(required=False, dump_only=True, allow_none=True, metadata={'description': 'Id del peluquero de la sesión; null para la dueña. Solo en el login.'})
    warnings = fields.List(fields.Str(), required=False, dump_only=True)
    
class LoginLocalSchema(Schema):
    email = fields.Str(required=True)
    password = fields.Str(required=True)
    
class ServiceSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    description = fields.Str()
    duration = fields.Int(required=True, validate=validate.Range(min=0))
    price = fields.Float(required=True, validate=validate.Range(min=0))
    work_group = fields.Int(required=True, load_only=True)
    active = fields.Bool(required=False, metadata={'description': '`false`: no se muestra en los listados ni admite reservas nuevas. Si se omite al actualizar, no cambia.'})
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)

class ServiceListParams(Schema):
    include_inactive = fields.Bool(required=False, load_default=False)

class WorkGroupSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    description = fields.Str()
    local_id = fields.Str(required=True, dump_only=True)
    active = fields.Bool(required=False)
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)

class WorkGroupListParams(Schema):
    include_inactive = fields.Bool(required=False, load_default=False)
   
class WorkGroupListSchema(ListSchema):
    work_groups = fields.Nested(WorkGroupSchema, many=True, dump_only=True)
    
class PublicWorkerSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    last_name = fields.Str()
    image = fields.Str(required=False, allow_none=True)

class PublicWorkerListSchema(ListSchema):
    workers = fields.Nested(PublicWorkerSchema, many=True, dump_only=True)   
class WorkerSchema(PublicWorkerSchema):
    email = fields.Str(validate=validate.Email())
    tlf = fields.Str(validate=validate.Length(min=9, max=13), required=False, allow_none=True)
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)
    work_groups = fields.List(fields.Int(), required=True, load_only=True)
    password = fields.Str(required=False, load_only=True, allow_none=True)

class WorkerListSchema(ListSchema):
    workers = fields.Nested(WorkerSchema, many=True, dump_only=True)

class PublicWorkGroupWorkerSchema(WorkGroupSchema):
    workers = fields.Nested(PublicWorkerSchema, many=True, dump_only=True)

class PublicWorkGroupWorkerListSchema(ListSchema):
    work_groups = fields.Nested(PublicWorkGroupWorkerSchema, many=True, dump_only=True)

class WorkGroupWorkerSchema(WorkGroupSchema):
    workers = fields.Nested(WorkerSchema, many=True, dump_only=True)
    
class WorkGroupWorkerListSchema(ListSchema):
    work_groups = fields.Nested(WorkGroupWorkerSchema, many=True, dump_only=True)

class WorkGroupServiceSchema(WorkGroupSchema):
    services = fields.Nested(ServiceSchema, many=True, dump_only=True, attribute='listed_services')
    
class WorkGroupServiceListSchema(ListSchema):
    work_groups = fields.Nested(WorkGroupServiceSchema, many=True, dump_only=True)
    
class WorkerWorkGroupSchema(WorkerSchema):
    work_groups = fields.Nested(WorkGroupServiceSchema(), many=True, dump_only=True)
class PublicWorkerWorkGroupSchema(PublicWorkerSchema):
    work_groups = fields.Nested(WorkGroupServiceSchema(), many=True, dump_only=True)
class PublicWorkerWorkListGroupSchema(ListSchema):
    workers = fields.Nested(PublicWorkerWorkGroupSchema(), many=True, dump_only=True)
    
class ServiceWorkGroup(ServiceSchema):
    work_group = fields.Nested(PublicWorkGroupWorkerSchema(), dump_only=True)
 
class ServiceWorkGroupListSchema(ListSchema):
    services = fields.Nested(ServiceWorkGroup, many=True, dump_only=True)
    
class WeekDaySchema(Schema):
    weekday = fields.Str(required=True, dump_only=True)
    name = fields.Str(required=True, dump_only=True)
    
class TimetableSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    opening_time = fields.Time(required=True)
    closing_time = fields.Time(required=True)
    description = fields.Str()
    local_id = fields.Str(required=True, dump_only=True)
    weekday_short = fields.Str(required=True, load_only=True)
    weekday = fields.Nested(WeekDaySchema(), dump_only=True)

class StatusSchema(Schema):
    status = fields.Str(required=True, dump_only=True)
    name = fields.Str(dump_only=True)
    
class BookingStatusChangeSchema(Schema):
    id = fields.Int(dump_only=True)
    status = fields.Nested(StatusSchema(), dump_only=True)

class PublicBookingSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    datetime_init = fields.DateTime(required=True)
    datetime_end = fields.DateTime(required=True, dump_only=True)
    worker = fields.Nested(PublicWorkerSchema(), dump_only=True)    
    
class PublicBookingListSchema(ListSchema):
    bookings = fields.Nested(PublicBookingSchema, many=True, dump_only=True)
    
class PublicBookingPatchSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    datetime_init = fields.DateTime(required=False)
    datetime_end = fields.DateTime(required=True, dump_only=True)
    worker = fields.Nested(PublicWorkerSchema(), dump_only=True)    

class BookedPricesMixin:
    """`services[].price` de una reserva es el precio con el que se reservó, no el vigente del catálogo (#340)."""

    @post_dump(pass_original=True)
    def apply_booked_prices(self, data, original, **kwargs):
        prices = getattr(original, 'booked_prices', None)
        if prices:
            for service in data.get('services') or []:
                if service.get('id') in prices:
                    service['price'] = prices[service['id']]
        return data

class BookingSchema(BookedPricesMixin, PublicBookingSchema):
    client_name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    client_email = fields.Str(required=True, validate=validate.Email())
    client_tlf = fields.Str(required=True, validate=validate.Length(min=9, max=13))
    comment = fields.Str()
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)
    status = fields.Nested(StatusSchema(), dump_only=True)
    total_price = fields.Float(required=True, dump_only=True)
    services = fields.Nested(ServiceSchema(), many=True, dump_only=True)
    uuid_log = fields.Str(required=False, dump_only=True)
    server_name = fields.Str(required=False, dump_only=True, description='Servidor (primario/secundario) en el que se creó la reserva.')
    services_ids = fields.List(fields.Int(), required=True, load_only=True)
    worker_id = fields.Int(required=False, load_only=True)

class BookingCreateSchema(BookingSchema):
    reminder_opt_in = fields.Bool(required=False, load_only=True, description='Estado de la casilla de recordatorios: `true` acepta, `false` rechaza de forma explícita. Si se omite, no se registra decisión y no se enviarán recordatorios. El texto de la casilla se obtiene en `GET /reminder/local/{local_id}/consent`.')

class WorkerBookingSchema(BookedPricesMixin, PublicBookingSchema):
    client_name = fields.Str(required=True, validate=validate.Length(min=3, max=45))
    comment = fields.Str()
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)
    status = fields.Nested(StatusSchema(), dump_only=True)
    total_price = fields.Float(required=True, dump_only=True)
    services = fields.Nested(ServiceSchema(), many=True, dump_only=True)
    uuid_log = fields.Str(required=False, dump_only=True)
    services_ids = fields.List(fields.Int(), required=True, load_only=True)
    worker_id = fields.Int(required=False, load_only=True)
    origin = fields.Str(dump_only=True, description='Quién creó la reserva: `W` web pública, `S` peluquero, `O` dueña, `A` administrador.')
    client_email = fields.Str(dump_only=True, description='Correo del cliente. El peluquero lo ve solo en sus propias reservas (decisión del 13/12/2026, #267).')
    client_tlf = fields.Str(dump_only=True, description='Teléfono del cliente. El peluquero lo ve solo en sus propias reservas (decisión del 13/12/2026, #267).')

class BookingPatchSchema(BookedPricesMixin, PublicBookingPatchSchema):
    client_name = fields.Str(required=False, validate=validate.Length(min=3, max=45))
    client_email = fields.Str(required=False, validate=validate.Email())
    client_tlf = fields.Str(required=False, validate=validate.Length(min=9, max=13))
    comment = fields.Str()
    datetime_created = fields.DateTime(dump_only=True)
    datetime_updated = fields.DateTime(dump_only=True)
    status = fields.Nested(StatusSchema(), dump_only=True)
    total_price = fields.Float(required=False, dump_only=True)
    services = fields.Nested(ServiceSchema(), many=True, dump_only=True)
    
    services_ids = fields.List(fields.Int(), required=False, load_only=True)
    worker_id = fields.Int(required=False, load_only=True)
    
class NewBookingSchema(Schema):
    booking = fields.Nested(BookingSchema(), required=True)
    session_token = fields.Str(required=True)
    timeout = fields.Float(required=True)
    email_confirm = fields.Bool(required=True, dump_only=True)
    
class IgnoreEchoedOriginMixin:
    """`PUT`/`PATCH /booking/{id}` del local: si el cliente reenvía lo que devolvió el `GET` (con `origin` y `created_by`, de solo lectura), esos campos se ignoran en vez de
    dar 422. Nunca se leen: el origen no se puede cambiar desde el cuerpo (#248). El `POST` público y el autenticado siguen rechazándolos con 422."""

    @pre_load
    def drop_echoed_origin(self, data, **kwargs):
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if key not in ('origin', 'created_by')}
        return data

class BookingAdminSchema(IgnoreEchoedOriginMixin, BookingSchema):
    new_status = fields.Str(required=True, load_only=True)
    origin = fields.Str(dump_only=True, description='Quién creó la reserva: `W` web pública, `S` peluquero, `O` dueña, `A` administrador.')
    created_by = fields.Method('get_created_by', dump_only=True, description='Solo la dueña del local y solo si `origin` es `S`: peluquero que la creó (`id`, `name`, `last_name`). `null` si no la creó un peluquero; no aparece para un peluquero.')
    email_confirm = fields.Bool(required=True, dump_only=True)
    email_confirmed = fields.Bool(required=True, dump_only=True)
    email_cancelled = fields.Bool(required=True, dump_only=True)
    email_updated = fields.Bool(required=True, dump_only=True)    
    def get_created_by(self, booking):
        if not requestIsOwner():
            return missing
        creation = booking.staff_creation
        return {'id': creation.worker.id, 'name': creation.worker.name, 'last_name': creation.worker.last_name} if creation else None

class BookingAdminPatchSchema(IgnoreEchoedOriginMixin, BookingPatchSchema):
    new_status = fields.Str(required=False, load_only=True)
   
class BookingListSchema(ListSchema):
    bookings = fields.Nested(BookingSchema, many=True, dump_only=True)

class BookingAdminListSchema(ListSchema):
    bookings = fields.Nested(BookingAdminSchema, many=True, dump_only=True)
    
class FileSchema(Schema):
    url = fields.Str(required=True)
    
class CommentSchema(Schema):
    comment = fields.Str(required=False)    
    
class FileSyncParams(Schema):
    dry_run = fields.Bool(required=False, load_default=False, description='Solo informa de lo que se haría; no escribe nada.')

class FileSyncResultSchema(Schema):
    dry_run = fields.Bool(dump_only=True)
    status = fields.Str(dump_only=True, description='`done`, `skipped` (ya hay otra en marcha o modo de pruebas) o `failed`.')
    note = fields.Str(dump_only=True, allow_none=True, description='Motivo: `already_running`, `staging`, `query_failed` o `empty_table`.')
    checked = fields.Int(dump_only=True, description='Ficheros registrados revisados.')
    unchanged = fields.Int(dump_only=True)
    downloaded = fields.List(fields.Str(), dump_only=True, description='Faltaban y se han descargado.')
    updated = fields.List(fields.Str(), dump_only=True, description='Habían cambiado y se han sustituido.')
    removed = fields.List(fields.Str(), dump_only=True, description='Ya no están en la base de datos; movidos a la papelera.')
    skipped = fields.List(fields.Dict(), dump_only=True, description='`{file, reason}`: `no_hash`, `recently_modified` o `unmanaged_path`.')
    failed = fields.List(fields.Dict(), dump_only=True, description='`{file, reason}`: se conserva la copia local y se reintenta en la siguiente ejecución.')

class BookingParams(Schema):
    date = fields.Date(required=False, description='Espefica una fecha para ver las reservas de todo el día.')
    datetime_init = fields.DateTime(required=False, description='Espefica una fecha y hora inicial para ver las reservas.')
    datetime_end = fields.DateTime(required=False, description='Espefica una fecha y hora final para ver las reservas.')
    format = fields.Str(required=False, description='Espefica el formato de la fecha y hora. Default: %Y-%m-%d %H:%M:%S')
    worker_id = fields.Int(required=False, description='ID del trabajador para filtrar las reservas.')
    work_group_id = fields.Int(required=False, description='ID del grupo de trabajo para filtrar las reservas.')
    free = fields.Bool(required=False, description='Muestra las reservas libres.')
    
class BookingWeekParams(BookingParams):
    days = fields.Int(required=False, description='Espefica el número de días de la semana a visualizar. Default: 7.')
    
class BookingAdminParams(BookingParams):
    status = fields.Str(required=False, description='Especifica el estado para filtrar las reservas (Ej: C,P).')
    name = fields.Str(required=False, description='Espefica el nombre del cliente para filtrar las reservas.')
    email = fields.Str(required=False, description='Espefica el email del cliente para filtrar las reservas.')
    tlf = fields.Str(required=False, description='Espefica el teléfono del cliente para filtrar las reservas.')
    
class BookingAdminWeekParams(BookingWeekParams):
    status = fields.Str(required=False, description='Espefica el estado para filtrar las reservas (Ej: C,P).')
    name = fields.Str(required=False, description='Espefica el nombre del cliente para filtrar las reservas.')
    email = fields.Str(required=False, description='Espefica el email del cliente para filtrar las reservas.')
    tlf = fields.Str(required=False, description='Espefica el teléfono del cliente para filtrar las reservas.')
    
class ClientSearchParams(Schema):
    q = fields.Str(required=True, validate=validate.Length(min=3, max=70), description='Qué buscar (mínimo 3 caracteres): con `@`, el principio de un correo; solo cifras, un teléfono (principio o final, con o sin prefijo 34); si no, un nombre (cada palabra escrita debe ser el principio de una palabra del nombre; una sola palabra también busca en el principio del correo). Los `%` y `_` son texto, no comodines.')
    limit = fields.Int(required=False, load_default=20, validate=validate.Range(min=1, max=50), description='Resultados por página (por defecto 20, máximo 50).')
    cursor = fields.Str(required=False, validate=validate.Length(max=200), description='`next_cursor` de la página anterior.')

class ClientHistoryParams(Schema):
    limit = fields.Int(required=False, load_default=20, validate=validate.Range(min=1, max=50), description='Reservas por página (por defecto 20, máximo 50).')
    cursor = fields.Str(required=False, validate=validate.Length(max=200), description='`next_cursor` de la página anterior.')

class ClientBookingRefSchema(Schema):
    id = fields.Int(dump_only=True)
    datetime_init = fields.DateTime(dump_only=True)

class ClientSummarySchema(Schema):
    client_id = fields.Int(dump_only=True)
    name = fields.Str(dump_only=True, allow_none=True, description='Nombre de la reserva más reciente de ese cliente (entre las que quien pregunta puede ver).')
    email = fields.Str(dump_only=True, allow_none=True, description='Correo de esa misma reserva.')
    phone = fields.Str(dump_only=True, allow_none=True, description='Teléfono de esa misma reserva, tal como lo escribió el cliente.')
    visits = fields.Int(dump_only=True, description='Reservas Hechas (o confirmadas y ya pasadas).')
    last_booking = fields.Nested(ClientBookingRefSchema, dump_only=True, allow_none=True, description='La última visita.')
    next_booking = fields.Nested(ClientBookingRefSchema, dump_only=True, allow_none=True, description='La próxima reserva confirmada o pendiente.')

class ClientSearchListSchema(Schema):
    clients = fields.Nested(ClientSummarySchema, many=True, dump_only=True)
    next_cursor = fields.Str(dump_only=True, allow_none=True, description='Cursor de la página siguiente; `null` si no hay más.')
    field = fields.Str(dump_only=True, description='Por qué campo se buscó: `name`, `email` o `phone`.')

class ClientHistoryServiceSchema(Schema):
    id = fields.Int(dump_only=True)
    name = fields.Str(dump_only=True)
    price = fields.Float(dump_only=True)

class ClientHistoryBookingSchema(Schema):
    id = fields.Int(dump_only=True)
    datetime_init = fields.DateTime(dump_only=True)
    datetime_end = fields.DateTime(dump_only=True)
    status = fields.Str(dump_only=True, description='Código del estado (`P`, `C`, `D`, `X`, `N`).')
    worker = fields.Dict(dump_only=True, allow_none=True, description='`{id, name, last_name}` del peluquero.')
    services = fields.Nested(ClientHistoryServiceSchema, many=True, dump_only=True)
    total_price = fields.Float(dump_only=True)

class ClientDetailSchema(Schema):
    client = fields.Nested(ClientSummarySchema, dump_only=True)
    bookings = fields.Nested(ClientHistoryBookingSchema, many=True, dump_only=True, description='Historial, de la más reciente a la más antigua.')
    next_cursor = fields.Str(dump_only=True, allow_none=True)

class ReminderConsentInfoSchema(Schema):
    reminders_enabled = fields.Bool(required=True, description='Si el local tiene los recordatorios activados; el frontend solo muestra la casilla si es `true`.')
    consent_text = fields.Str(required=True, description='Texto de la casilla de consentimiento que debe mostrarse junto a ella.')

class BookingSessionParams(Schema):
    session = fields.Str(required=True)
    
class DeleteParams(Schema):
    force = fields.Bool(required=False, description='Fuerza la eliminación del item incluso si tiene reservas.')
    comment = fields.Str(required=False, description='Comentario para la eliminación.')
    
class NotifyParams(Schema):
    notify = fields.Bool(required=False, description='Notifica a los clientes de la acción.')
class AbsentParams(Schema):
    force = fields.Bool(required=False, description='Solo la dueña del local: permite marcar como ausente una reserva cuya cita aún no ha terminado. Se ignora para un peluquero.')

class UpdateParams(NotifyParams):
    force = fields.Bool(required=False, description='Fuerza la actualización del item incluso si tiene reservas.')
    
class LocalAdminParams(Schema):
    name = fields.Str(required=False, description='Espefica el nombre para filtrar locales.')
    email = fields.Str(required=False, description='Espefica el email para filtrar locales.')
    tlf = fields.Str(required=False, description='Espefica el teléfono para filtrar locales.')
    address = fields.Str(required=False, description='Espefica la dirección para filtrar locales.')
    postal_code = fields.Str(required=False, description='Espefica el código postal para filtrar locales.')
    village = fields.Str(required=False, description='Espfica la población para filtrar locales.')
    province = fields.Str(required=False, description='Espfica la provincia para filtrar locales.')
    location = fields.Str(required=False, description='Espfica la zona horaria para filtrar locales.')
    date_created = fields.DateTime(required=False, description='Espfica la fecha de creación para filtrar locales.')
    datetime_init = fields.DateTime(required=False, description='Espfica una fecha y hora inicial de creación para filtrar locales.')
    datetime_end = fields.DateTime(required=False, description='Espfica una fecha y hora final de creación para filtrar locales.')
    
class CloseDaysSchema(Schema):
    id = fields.Int(required=True, dump_only=True)
    datetime_init = fields.DateTime(required=True, description='Fecha de inicio del cierre.')
    datetime_end = fields.DateTime(required=True, description='Fecha de fin del cierre.')
    description = fields.Str(description='Descripción del cierre.')
    
class CloseDaysParams(Schema):
    datetime_init = fields.DateTime(required=False, description='Espefica una fecha y hora inicial para ver los cierres.')
    datetime_end = fields.DateTime(required=False, description='Espefica una fecha y hora final para ver los cierres.')

class FallbackReportResponseSchema(Schema):
    id = fields.Str(required=True, dump_only=True)
    datetime = fields.DateTime(required=True, dump_only=True)

class HealthSchema(Schema):
    status = fields.Str(required=True, dump_only=True)

class VersionSchema(Schema):
    version = fields.Str(required=True, dump_only=True)


# ---- Estadísticas (#246, docs/stats-api.md). Las respuestas se documentan aquí; las construye helpers/Stats.py ----
from helpers.Stats import BUCKETS as STATS_BUCKETS, COMPARE as STATS_COMPARE, DIMENSIONS as STATS_DIMENSIONS, FILTERS as STATS_FILTERS, METRICS as STATS_METRICS, ORDER_DIRECTIONS as STATS_ORDER_DIRECTIONS, STATUSES as STATS_STATUSES


class StatsRangeParams(Schema):
    datetime_init = fields.Str(required=False, description='Primer día (YYYY-MM-DD o YYYY-MM-DD HH:MM:SS; solo cuenta la fecha). Si falta: la primera reserva del local.')
    datetime_end = fields.Str(required=False, description='Último día, incluido. Si falta: hoy + 60 días.')
    bucket = fields.Str(required=False, validate=validate.OneOf(STATS_BUCKETS), description='Tramo de la evolución: day o month. Por defecto day si el rango dura 62 días o menos.')
    worker_id = fields.Int(required=False, validate=validate.Range(min=0, max=2**31 - 1), description='Filtra a un peluquero (0 = reservas sin asignar).')


class StatsDashboardParams(StatsRangeParams):
    compare = fields.Str(required=False, validate=validate.OneOf(STATS_COMPARE), description='previous: añade las cifras del periodo anterior (mes natural, año natural o rango de igual duración).')
    include = fields.Str(required=False, description='Secciones que se piden, separadas por comas: kpis, series, statuses, weekdays, hours, services, workers, top_clients, service_pairs, reminders. Por defecto las ocho primeras.')


class StatsRangeSchema(Schema):
    datetime_init = fields.Str(dump_only=True)
    datetime_end = fields.Str(dump_only=True)
    bucket = fields.Str(dump_only=True)
    worker_id = fields.Int(dump_only=True, allow_none=True)
    rule = fields.Str(dump_only=True)


class StatsFreshnessSchema(Schema):
    warehouse_synced_at = fields.Str(dump_only=True, allow_none=True, description='Última sincronización del almacén (el ETL va como mucho 5 minutos por detrás).')
    cached = fields.Bool(dump_only=True)


class StatsKpisSchema(Schema):
    total = fields.Int(dump_only=True)
    active = fields.Int(dump_only=True, description='Reservas con estado distinto de X (cancelada) y N (ausente).')
    cancelled = fields.Int(dump_only=True)
    no_shows = fields.Int(dump_only=True, description='Reservas marcadas como ausentes (estado N).')
    no_show_rate = fields.Float(dump_only=True, allow_none=True, description='Ausentes / (activas + ausentes). null sin reservas.')
    lost_revenue = fields.Float(dump_only=True, description='Precio de los servicios de las reservas ausentes.')
    revenue = fields.Float(dump_only=True)
    avg_ticket = fields.Float(dump_only=True)
    booked_minutes = fields.Int(dump_only=True)
    booked_minutes_to_date = fields.Int(dump_only=True)
    capacity_minutes = fields.Int(dump_only=True)
    occupancy = fields.Float(dump_only=True, allow_none=True)
    occupancy_to_date = fields.Float(dump_only=True, allow_none=True)
    clients = fields.Int(dump_only=True, description='Clientes distintos (las reservas sin cliente enlazado no cuentan aquí).')
    new_clients = fields.Int(dump_only=True)
    repeat_clients = fields.Int(dump_only=True)
    lead_days_avg = fields.Float(dump_only=True, allow_none=True)
    avg_duration_minutes = fields.Float(dump_only=True, allow_none=True)
    days_with_bookings = fields.Int(dump_only=True)
    bookings_per_worked_day = fields.Float(dump_only=True, allow_none=True)
    best_day = fields.Dict(dump_only=True, allow_none=True)
    first_booking = fields.Str(dump_only=True, allow_none=True)


class StatsCompareSchema(Schema):
    range = fields.Nested(StatsRangeSchema, dump_only=True)
    kpis = fields.Nested(StatsKpisSchema, dump_only=True)


class StatsSeriesPointSchema(Schema):
    key = fields.Str(dump_only=True)
    count = fields.Int(dump_only=True)
    cancelled = fields.Int(dump_only=True)
    revenue = fields.Float(dump_only=True)
    booked_minutes = fields.Int(dump_only=True)


class StatsWeekdaySchema(Schema):
    weekday = fields.Str(dump_only=True)
    count = fields.Int(dump_only=True)
    revenue = fields.Float(dump_only=True)


class StatsHourSchema(Schema):
    hour = fields.Int(dump_only=True)
    count = fields.Int(dump_only=True)
    booked_minutes = fields.Int(dump_only=True)


class StatsServiceSchema(Schema):
    name = fields.Str(dump_only=True)
    count = fields.Int(dump_only=True)
    revenue = fields.Float(dump_only=True)
    booked_minutes = fields.Int(dump_only=True)
    revenue_per_hour = fields.Float(dump_only=True, allow_none=True)


class StatsWorkerSchema(Schema):
    id = fields.Int(dump_only=True, description='0 = reservas sin asignar.')
    name = fields.Str(dump_only=True, allow_none=True)
    last_name = fields.Str(dump_only=True, allow_none=True)
    count = fields.Int(dump_only=True)
    revenue = fields.Float(dump_only=True)
    booked_minutes = fields.Int(dump_only=True)
    occupancy = fields.Float(dump_only=True, allow_none=True)


class StatsTopClientSchema(Schema):
    name = fields.Str(dump_only=True, description='Nombre de su reserva más reciente, o «Cliente anonimizado». Nunca teléfono, correo ni identificador.')
    count = fields.Int(dump_only=True)
    revenue = fields.Float(dump_only=True)
    last_day = fields.Str(dump_only=True)


class StatsServicePairSchema(Schema):
    a = fields.Str(dump_only=True)
    b = fields.Str(dump_only=True)
    count = fields.Int(dump_only=True)


class StatsRemindersSchema(Schema):
    by_channel = fields.List(fields.Dict(), dump_only=True, description='Por canal: total y recuento por estado.')
    consent = fields.Dict(dump_only=True, description='Reservas con la casilla aceptada, no aceptada o sin dato.')
    no_show_by_consent = fields.Dict(dump_only=True, description='Por casilla (accepted, rejected, unknown): citas pasadas, ausencias y tasa.')


class StatsDashboardSchema(Schema):
    range = fields.Nested(StatsRangeSchema, dump_only=True)
    freshness = fields.Nested(StatsFreshnessSchema, dump_only=True)
    kpis = fields.Nested(StatsKpisSchema, dump_only=True)
    compare = fields.Nested(StatsCompareSchema, dump_only=True)
    series = fields.Nested(StatsSeriesPointSchema, many=True, dump_only=True)
    statuses = fields.Dict(keys=fields.Str(), values=fields.Int(), dump_only=True)
    weekdays = fields.Nested(StatsWeekdaySchema, many=True, dump_only=True)
    hours = fields.Nested(StatsHourSchema, many=True, dump_only=True)
    services = fields.Nested(StatsServiceSchema, many=True, dump_only=True)
    workers = fields.Nested(StatsWorkerSchema, many=True, dump_only=True)
    top_clients = fields.Nested(StatsTopClientSchema, many=True, dump_only=True)
    service_pairs = fields.Nested(StatsServicePairSchema, many=True, dump_only=True)
    reminders = fields.Nested(StatsRemindersSchema, dump_only=True)
    origins = fields.List(fields.Dict(), dump_only=True, description='Por origen (`W` web, `S` peluquero, `O` dueña, `A` administrador): reservas activas e ingresos.')


class StatsQueryFiltersSchema(Schema):
    worker_id = fields.Int(required=False, validate=validate.Range(min=0, max=2**31 - 1))
    service_id = fields.Int(required=False, validate=validate.Range(min=1, max=2**31 - 1))
    status = fields.List(fields.Str(validate=validate.OneOf(STATS_STATUSES)), required=False, validate=validate.Length(max=len(STATS_STATUSES)))


class StatsOrderSchema(Schema):
    metric = fields.Str(required=True, validate=validate.OneOf(STATS_METRICS))
    direction = fields.Str(required=False, validate=validate.OneOf(STATS_ORDER_DIRECTIONS), load_default='asc')


class StatsQuerySchema(Schema):
    datetime_init = fields.Str(required=False)
    datetime_end = fields.Str(required=False)
    metrics = fields.List(fields.Str(validate=validate.OneOf(STATS_METRICS)), required=True, validate=validate.Length(min=1, max=len(STATS_METRICS)),
                          description='Métricas de la lista cerrada: ' + ', '.join(STATS_METRICS) + '.')
    group_by = fields.List(fields.Str(validate=validate.OneOf(STATS_DIMENSIONS)), required=False, validate=validate.Length(max=2),
                           description='Hasta 2 agrupaciones de: ' + ', '.join(STATS_DIMENSIONS) + '. No todas las combinaciones existen: ver GET /stats/catalog.')
    filters = fields.Nested(StatsQueryFiltersSchema, required=False)
    order_by = fields.Nested(StatsOrderSchema, required=False)
    limit = fields.Int(required=False, validate=validate.Range(min=1, max=100000))


class StatsQueryResultSchema(Schema):
    range = fields.Nested(StatsRangeSchema, dump_only=True)
    columns = fields.List(fields.Str(), dump_only=True)
    rows = fields.List(fields.List(fields.Raw()), dump_only=True)
    total_rows = fields.Int(dump_only=True)
    truncated = fields.Bool(dump_only=True)
    labels = fields.Dict(dump_only=True, description='Nombres de los ids de worker y service que salen en las filas.')
    freshness = fields.Nested(StatsFreshnessSchema, dump_only=True)


class StatsCatalogSchema(Schema):
    first_day = fields.Str(dump_only=True, allow_none=True)
    warehouse_synced_at = fields.Str(dump_only=True, allow_none=True)
    dashboard = fields.Dict(dump_only=True)
    query = fields.Dict(dump_only=True)
    limits = fields.Dict(dump_only=True)

class PrivacyLinkRequestSchema(Schema):
    """Solicitud pública de acceso o supresión (#223, #224). Siempre por correo (el enlace llega a él); el teléfono es una ayuda opcional del acceso, no una identidad (#132)."""
    local_id = fields.Str(required=True, validate=validate.Length(min=1, max=32), description='Local al que se piden los datos.')
    email = fields.Str(required=False, validate=[validate.Length(max=70), validate.Email()], description='Correo al que se enviará el enlace de un solo uso.')
    phone = fields.Str(required=False, validate=validate.Length(max=20), description='Opcional, solo para el acceso: un móvil que conste en una reserva ya pasada y Hecha de ese correo. Si no cumple eso (o está en la lista de excluidos del local) se ignora sin avisar.')
    website = fields.Str(required=False, load_default='', validate=validate.Length(max=200), description='Campo trampa: debe ir vacío (lo rellenan los bots).')


class PrivacyAcceptedSchema(Schema):
    message = fields.Str(dump_only=True, description='Siempre el mismo texto, haya o no datos asociados al correo.')


class PrivacyTokenSchema(Schema):
    token = fields.Str(required=True, validate=validate.Length(min=20, max=100), description='Token del enlace recibido por correo.')


class PrivacyLinkStatusSchema(Schema):
    kind = fields.Str(dump_only=True, description='`access` o `erasure`.')
    expires = fields.Str(dump_only=True, description='Caducidad del enlace (UTC, ISO 8601).')


class PrivacyAdminSubjectSchema(Schema):
    local_id = fields.Str(required=True, validate=validate.Length(min=1, max=32))
    email = fields.Str(required=False, validate=[validate.Length(max=70), validate.Email()])
    phone = fields.Str(required=False, validate=validate.Length(max=20))

class PrivacyErasureResultSchema(Schema):
    status = fields.Str(dump_only=True, description='`erased`, `no_data` (nada que suprimir: la operación es idempotente) o `dry_run`.')
    bookings = fields.Int(dump_only=True, description='Reservas borradas (o que se borrarían).')
    cancelled_future = fields.Int(dump_only=True, description='De ellas, reservas futuras que se cancelaron y se avisó al cliente.')
    clients = fields.Int(dump_only=True, description='Fichas de cliente borradas.')
    blocklist_pseudonymized = fields.Int(dump_only=True, description='Bajas de recordatorios que se conservan seudonimizadas.')
    excluded_phones = fields.Int(dump_only=True, description='Teléfonos excluidos del local que se borraron (solo al suprimir por teléfono: es un ajuste del salón).')
    distinct_emails = fields.Int(dump_only=True, description='Correos distintos entre las reservas afectadas; más de uno indica un teléfono compartido.')


class PrivacyAdminErasureSchema(Schema):
    local_id = fields.Str(required=True, validate=validate.Length(min=1, max=32))
    email = fields.Str(required=False, validate=[validate.Length(max=70), validate.Email()])
    phone = fields.Str(required=False, validate=validate.Length(max=20))
    dry_run = fields.Bool(required=False, load_default=False, description='Solo cuenta lo que se haría; no escribe nada ni envía correos.')
    confirm = fields.Bool(required=False, load_default=False, description='Obligatorio para borrar de verdad (si no es dry_run). El borrado es irreversible salvo restaurar una copia.')
    accept_shared = fields.Bool(required=False, load_default=False, description='Por teléfono: obligatorio si las reservas son de más de un correo (un teléfono compartido): se avisa y se borra a todas esas personas.')

