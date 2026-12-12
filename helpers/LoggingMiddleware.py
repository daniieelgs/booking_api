import functools
import json

from flask import Response, g
import werkzeug

from globals import log
from helpers.security import generateUUID
from db import db

def default_json_encoder(obj):
    if isinstance(obj, db.Model):
        return obj.to_dict()
    return obj

def log_route(f):
    """Inyecta `_uuid` (el del flujo de la petición, ver helpers/RequestLogging.py) y convierte las excepciones no controladas en un
    500 JSON (y las relanza). El registro de la petición (método, ruta, estado, duración) lo escribe `register_request_logging`."""
    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        uuid = g.get('log_uuid') or generateUUID()

        try:
            response = f(*args, **kwargs, _uuid=uuid)
        except werkzeug.exceptions.HTTPException:
            raise  # la respuesta de error (con su estado) queda en la línea http.request
        except Exception as e:
            log("Unhandled error in the handler", uuid=uuid, event='http.error', level="ERROR", error=e)
            try:
                e._booking_logged = True  # Flask no la repite desde su propio logger (helpers/StructuredLog.py)
            except Exception:
                pass
            raise e

        if not isinstance(response, Response):
            response = Response(response=json.dumps(response), mimetype='application/json')

        return response

    return decorated_function
