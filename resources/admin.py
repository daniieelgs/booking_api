
from flask import request
import jwt
from helpers.error.SecurityError.AdminTokenIdentityException import AdminTokenIdentityException
from helpers.error.SecurityError.AdminTokenRoleException import AdminTokenRoleException
from helpers.error.SecurityError.NoTokenProvidedException import NoTokenProvidedException
from helpers.error.SecurityError.TokenNotFound import TokenNotFoundException
from helpers.FileSync import run_sync
from helpers.LocalController import getLocals

from helpers.LoggingMiddleware import log_route
from helpers.security import check_admin_request, decodeJWT, generateTokens
from flask_smorest import Blueprint, abort
from flask.views import MethodView

from globals import ADMIN_IDENTITY, ADMIN_ROLE, log
from models.local import LocalModel
from models.session_token import SessionTokenModel
from schema import FileSyncParams, FileSyncResultSchema, LocalAdminParams, LocalListSchema, LocalTokensSchema

blp = Blueprint('admin', __name__, description='Endpoints de administrador.')

@blp.route('tokens/local/<string:local_id>')
class LocalTokens(MethodView):

    @log_route
    @blp.response(404, description='El local no existe. El token administrativo no existe.')
    @blp.response(403, description='No tienes permisos para usar este endpoint.')
    @blp.response(401, description='Falta cabecera de autorización. El token ha expirado.')
    @blp.response(200, LocalTokensSchema)
    def post(self, local_id, _uuid = None):
        """
        Devuelve tokens de sesión para el local.
        """
        log("Generating tokens for local...", uuid=_uuid)
        token_header = request.headers.get('Authorization')

        if not token_header or not token_header.startswith('Bearer '):
            log("Missing Authorization Header", uuid=_uuid, level="WARNING")
            return abort(401, message='Missing Authorization Header')
        
        token = token_header.split(' ', 1)[1]
                
        try:
            token_decoded = decodeJWT(token)
        except jwt.exceptions.ExpiredSignatureError:
            log("The token has expired.", uuid=_uuid, level="WARNING")
            abort(401, message = 'The token has expired.')
        
        identity = token_decoded['sub']
        id = token_decoded['token']
        
        if identity != ADMIN_IDENTITY:
            log("You are not allowed to use this endpoint.", uuid=_uuid, level="WARNING")
            abort(403, message = 'You are not allowed to use this endpoint.')
        
        token = SessionTokenModel.query.get_or_404(id)
        
        local = LocalModel.query.get_or_404(local_id)
        
        if token.user_session.user != ADMIN_ROLE:
            log("You are not allowed to use this endpoint.", uuid=_uuid, level="WARNING")
            abort(403, message = 'You are not allowed to use this endpoint.')
            
        access_token, refresh_token = generateTokens(local.id, local.id, access_token=True, refresh_token=True)
        
        log("Tokens generated for local.", uuid=_uuid)
        
        return {'access_token': access_token, 'refresh_token': refresh_token, 'local': local}
    
@blp.route('local/all')
class LocalAll(MethodView):

    @log_route
    @blp.arguments(LocalAdminParams, location='query')
    @blp.response(404, description='El local no existe. El token administrativo no existe.')
    @blp.response(403, description='No tienes permisos para usar este endpoint.')
    @blp.response(401, description='Falta cabecera de autorización. El token ha expirado.')
    @blp.response(200, LocalListSchema)
    def get(self, params, _uuid = None):
        """
        Devuelve todos los locales.
        """
        log("Getting all locals...", uuid=_uuid)
        token_header = request.headers.get('Authorization')

        if not token_header or not token_header.startswith('Bearer '):
            log("Missing Authorization Header", uuid=_uuid, level="WARNING")
            return abort(401, message='Missing Authorization Header')
        
        token = token_header.split(' ', 1)[1]
        
        try:
            token_decoded = decodeJWT(token)
        except jwt.exceptions.ExpiredSignatureError:
            log("The token has expired.", uuid=_uuid, level="WARNING")
            abort(401, message = 'The token has expired.')
        
        identity = token_decoded['sub']
        id = token_decoded['token']
        
        if identity != ADMIN_IDENTITY:
            log("You are not allowed to use this endpoint.", uuid=_uuid, level="WARNING")
            abort(403, message = 'You are not allowed use this endpoint.')
        
        token = SessionTokenModel.query.get_or_404(id)
        
        if token.user_session.user != ADMIN_ROLE:
            log("You are not allowed to use this endpoint.", uuid=_uuid, level="WARNING")
            abort(403, message = 'You are not allowed to use this endpoint.')
        
        locals = getLocals(params)
                
        return {'locals': locals, 'total': len(locals)}
        
@blp.route('files/sync')
class FilesSync(MethodView):

    @log_route
    @blp.arguments(FileSyncParams, location='query')
    @blp.response(403, description='No tienes permisos para usar este endpoint.')
    @blp.response(401, description='Falta cabecera de autorización. El token no existe, no es válido o ha expirado.')
    @blp.response(200, FileSyncResultSchema)
    def post(self, params, _uuid = None):
        """
        Sincroniza los ficheros públicos (logos, galería y páginas) de ESTE servidor con la base de datos: descarga los que faltan o han
        cambiado desde su servidor de origen y mueve a una papelera los que ya no están registrados. Con `dry_run=true` solo informa.
        """
        try:
            check_admin_request(request)
        except NoTokenProvidedException:
            abort(401, message='Missing Authorization Header.')
        except jwt.exceptions.PyJWTError:
            abort(401, message='The token is not valid or has expired.')
        except (AdminTokenIdentityException, AdminTokenRoleException):
            abort(403, message='You are not allowed to use this endpoint.')
        except TokenNotFoundException:
            abort(401, message='The token does not exist.')

        return run_sync(dry_run=params['dry_run'], uuid=_uuid).as_dict()
        