from db import db

class SessionTokenModel(db.Model):
    __tablename__ = "session_token"
    
    id = db.Column(db.String(32), primary_key=True)
    jti = db.Column(db.String(36), unique=True, nullable=False)
    local_id = db.Column(db.Integer, db.ForeignKey('local.id'), unique=False, nullable=True)
    local = db.relationship('LocalModel', back_populates='tokens')
    datetime_created = db.Column(db.DateTime, nullable=True)
    # Caducidad del JWT (`exp`) como UTC naive. NULL solo en las filas anteriores a #215: la purga no las toca (se desconoce su caducidad)
    datetime_expires = db.Column(db.DateTime, nullable=True, index=True)
    user_session_id = db.Column(db.Integer, db.ForeignKey('user_session.id'), nullable=False)
    name = db.Column(db.String(30), nullable=True)
    user_id = db.Column(db.Integer, nullable=True)
    
    user_session = db.relationship('UserSessionModel', back_populates='tokens')