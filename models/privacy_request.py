from db import db

PRIVACY_KINDS = ('access', 'erasure')
PRIVACY_CHANNELS = ('email', 'phone', 'admin')  # por dónde se verificó la identidad; `admin` = lo hizo el administrador a petición del titular por otra vía
PRIVACY_STATUSES = ('sent', 'no_data', 'completed', 'failed', 'expired')


class PrivacyRequestModel(db.Model):
    """Registro de una solicitud de acceso o supresión (#223, #224), para poder demostrar que se atendió y cuándo.

    **No guarda el correo ni el teléfono en claro**: de forma permanente solo `identifier_hmac`, un HMAC-SHA256 con la clave `PRIVACY_HMAC_KEY` (`helpers/Privacy.py`). Del
    enlace de un solo uso solo se guarda `token_hash` (SHA-256 del token, que tiene 256 bits de entropía). Mientras el enlace está vivo, el identificador va además **cifrado**
    en `identifier_enc` (Fernet, `CRYPTO_KEY`), porque al confirmar hay que saber de quién son los datos (y, en el acceso, el teléfono opcional del formulario en `phone_enc`); se pone a NULL junto con `token_hash` al consumirse, fallar o
    caducar (la purga limpia los caducados).
    `status`: `sent` = enlace enviado y pendiente; `no_data` = no había datos (no se envía nada); `completed` = se entregó el informe o se ejecutó el
    borrado; `failed` = no se pudo enviar el enlace; `expired` = el enlace caducó sin usarse. Estas filas son datos seudónimos y se conservan lo que dicte `docs/retention.md`.
    """
    __tablename__ = 'privacy_request'
    __table_args__ = (
        db.UniqueConstraint('token_hash', name='uq_privacy_request_token'),
        db.CheckConstraint("kind IN (%s)" % ', '.join("'%s'" % k for k in PRIVACY_KINDS), name='ck_privacy_request_kind'),
        db.CheckConstraint("channel IN (%s)" % ', '.join("'%s'" % c for c in PRIVACY_CHANNELS), name='ck_privacy_request_channel'),
        db.CheckConstraint("status IN (%s)" % ', '.join("'%s'" % s for s in PRIVACY_STATUSES), name='ck_privacy_request_status'),
        db.Index('ix_privacy_request_identifier', 'local_id', 'identifier_hmac'),
    )

    id = db.Column(db.Integer, primary_key=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id', ondelete='CASCADE'), nullable=False)
    kind = db.Column(db.String(10), nullable=False)
    channel = db.Column(db.String(10), nullable=False)
    identifier_hmac = db.Column(db.String(64), nullable=False)
    token_hash = db.Column(db.String(64), nullable=True)
    identifier_enc = db.Column(db.Text, nullable=True)  # identificador cifrado mientras el enlace esté vivo; NULL el resto del tiempo
    phone_enc = db.Column(db.Text, nullable=True)  # teléfono verificado del formulario de acceso, cifrado igual que `identifier_enc` y con su mismo ciclo de vida
    status = db.Column(db.String(10), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)  # UTC
    datetime_expires = db.Column(db.DateTime, nullable=True)  # UTC; NULL si no hay enlace
    datetime_completed = db.Column(db.DateTime, nullable=True)  # UTC
    admin_token_id = db.Column(db.String(32), nullable=True)  # `session_token.id` del administrador que lo hizo (canal `admin`); sin FK: el token se purga antes que este registro
