import os
import secrets
import string
import datetime
import uuid

import jwt

from cryptography.fernet import Fernet


from globals import log, log_exception
from globals import ADMIN_IDENTITY, ADMIN_ROLE, CRYPTO_KEY, DEFAULT_CRYPTO_JWT, JWT_ALGORITHM, LOCAL_ROLE, PASSWORD_SIZE, EXPIRE_TOKEN, EXPIRE_ACCESS, SECRET_JWT

from sqlalchemy.exc import SQLAlchemyError
from flask_jwt_extended import create_access_token, create_refresh_token, decode_token

from db import db, addAndCommit
from helpers.DatetimeHelper import now
from helpers.error.SecurityError.AdminTokenRoleException import AdminTokenRoleException
from helpers.error.SecurityError.AdminTokenIdentityException import AdminTokenIdentityException
from helpers.error.SecurityError.NoTokenProvidedException import NoTokenProvidedException
from helpers.error.SecurityError.TokenNotFound import TokenNotFoundException
from models.session_token import SessionTokenModel
from models.user_session import UserSessionModel

def generatePassword(size = PASSWORD_SIZE):
    characters = string.ascii_letters + string.digits + string.punctuation
    return ''.join(secrets.choice(characters) for i in range(size))

def generateTokens(identity, localId, access_token = False, refresh_token = True, claims = {}, expire_refresh = datetime.timedelta(days=EXPIRE_TOKEN), expire_access = datetime.timedelta(minutes=EXPIRE_ACCESS), user_role = LOCAL_ROLE, user_id = None):
    
    token_fresh = None
    token_refresh = None
    
    saveToken = []
       
    if access_token:
        tokenId = uuid.uuid4().hex
        claims['token'] = tokenId
        token_fresh = create_access_token(identity=identity, additional_claims=claims, expires_delta=expire_access, fresh=True)
        
        saveToken.append(token_fresh)
        
    if refresh_token:
        tokenId = uuid.uuid4().hex
        claims['token'] = tokenId
        token_refresh = create_refresh_token(identity=identity, additional_claims=claims, expires_delta=expire_refresh)
        
        saveToken.append(token_refresh)
       
    user_session_id = UserSessionModel.query.filter_by(user = user_role).first().id
       
    decoded = [decode_token(token) for token in saveToken]
    addAndCommit(*[SessionTokenModel(id = d['token'], jti = d['jti'], local_id = localId, user_session_id = user_session_id, user_id = user_id,
                                     datetime_expires = tokenExpiry(d)) for d in decoded])
    
    if token_fresh and token_refresh: 
        return token_fresh, token_refresh

    return token_fresh if token_fresh else token_refresh
 
def requestIsOwner() -> bool:
    """La sesión de la petición en curso es la de la dueña del local (rol `L`). Falla cerrado: sin petición, sin token o con cualquier error, `False`.
    Se calcula una vez por petición. Sirve a los schemas que ocultan un campo a los peluqueros (p. ej. `created_by`)."""
    from flask import g, has_request_context
    if not has_request_context():
        return False
    try:
        from flask_jwt_extended import get_jwt
        token_id = get_jwt()['token']
    except Exception:
        return False
    cached = getattr(g, 'owner_session', None)  # (id del token, es dueña): ligado al token, así nunca se reutiliza con otra identidad
    if cached is None or cached[0] != token_id:
        try:
            token = SessionTokenModel.query.get(token_id)
            owner = bool(token and token.user_session.user == LOCAL_ROLE)
        except Exception:
            owner = False
        cached = g.owner_session = (token_id, owner)
    return cached[1]

def ownerOnly(func):
    """Decorador para los handlers que solo puede hacer la dueña del local (rol `L`): gestionar servicios, peluqueros, grupos de trabajo, horario, datos del
    local y ficheros. El peluquero (`W`) y cualquier otro rol reciben 403 (#295). Va **debajo** de `@jwt_required`, pegado a la función: falla cerrado
    (sin token válido en la base de datos, 403). Los `GET` que pinta la agenda no lo llevan."""
    from functools import wraps
    from flask_smorest import abort

    @wraps(func)
    def wrapper(*args, **kwargs):
        if not requestIsOwner():
            log('A non-owner session tried an owner-only action.', level='WARNING', event='app.message')
            abort(403, message = 'You are not allowed to do this.')
        return func(*args, **kwargs)
    return wrapper

def tokenExpiry(decoded):
    """Caducidad del JWT como UTC naive, o None si el token no caduca (sin `exp`): la purga (#215) nunca borra esos."""
    exp = decoded.get('exp')
    return datetime.datetime.fromtimestamp(exp, datetime.timezone.utc).replace(tzinfo = None) if exp is not None else None

def getTokenId(token):
    return decode_token(token)['token']
 
def decodeToken(token):
    return decode_token(token)

def decodeJWT(token):
    return jwt.decode(token, key=SECRET_JWT, algorithms=[JWT_ALGORITHM])

def generateUUID():
    return uuid.uuid4().hex

def logOutAll(local_id):
    
    SessionTokenModel.query.filter(SessionTokenModel.local_id == local_id).delete()
    db.session.commit()
    
def encrypt_str(txt, key = CRYPTO_KEY):
    cipher_suite = Fernet(key)
    return cipher_suite.encrypt(txt.encode())

def decrypt_str(txt, key = CRYPTO_KEY):
    cipher_suite = Fernet(key)
    return cipher_suite.decrypt(txt).decode()

def check_admin_token(token):
    try:
        jwt_decoded = decodeJWT(token)
        
        identity = jwt_decoded['sub']
        id = jwt_decoded['token']
        
        if identity != ADMIN_IDENTITY:
            # abort(403, message = 'You are not allowed to create a local.')
            raise AdminTokenIdentityException()
        
        token = SessionTokenModel.query.get(id)
        
        if not token:
            raise TokenNotFoundException('The token does not exist.')
        
        if token.user_session.user != ADMIN_ROLE:
            # abort(403, message = 'You are not allowed to create a local.')
            raise AdminTokenRoleException()
        
        return id, identity
    
    except Exception as e:
        log_exception()
        raise e
    
def check_admin_request(request):
    token_header = request.headers.get('Authorization')

    if not token_header or not token_header.startswith('Bearer '):
        raise NoTokenProvidedException('Missing Authorization Header.')
    
    return check_admin_token(token_header.split(' ')[1])

