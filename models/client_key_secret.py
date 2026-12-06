from db import db


class ClientKeySecretModel(db.Model):
    """Clave maestra del `client_key` (#219), cifrada con AES-256-GCM. Una fila por versión; la vigente es la de mayor `version`.

    Nunca guarda la clave en claro: `wrapped_key` es `nonce (12 B) + clave cifrada (32 B) + etiqueta (16 B)`, ligada a su `version`
    como dato asociado (una fila no se puede cambiar por otra). La clave que la abre (`CLIENT_KEY_KEK`) vive solo en el entorno del
    servidor que la usa, nunca en la BD ni en los backups. Rotar es insertar una versión nueva; las antiguas se retiran cuando todo
    lo que dependía de ellas se ha recalculado. No contiene datos de ningún cliente.
    """
    __tablename__ = 'client_key_secret'
    __table_args__ = (
        db.UniqueConstraint('version', name='uq_client_key_secret_version'),
    )

    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.Integer, nullable=False)
    wrapped_key = db.Column(db.LargeBinary(60), nullable=False)
    datetime_created = db.Column(db.DateTime, nullable=False)  # UTC
