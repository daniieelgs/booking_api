"""Cabeceras de seguridad de las respuestas de la API.

Solo las que no pueden afectar a la web ni a una reserva, sea cual sea el navegador (los que no las conocen las ignoran):

- `X-Content-Type-Options: nosniff`: el navegador no reinterpreta el contenido como otro tipo.
- `X-Frame-Options: DENY`: ninguna página puede incrustar la API en un marco. No afecta a `fetch`/XHR.
- `Content-Security-Policy`, solo en JSON: si alguien abre la respuesta como página, no se ejecuta nada. No se pone en HTML porque rompería Swagger UI.

`/public` (imágenes y páginas subidas por el local) queda fuera a propósito: se sirve con el tipo MIME que mandó quien subió el fichero, y con
`nosniff` un navegador podría bloquear una imagen mal etiquetada que hoy se ve; además, un frontend podría previsualizar las páginas en un marco.

No se añaden `Cross-Origin-Resource-Policy` (bloquearía las imágenes en la web, que es otro dominio) ni `X-XSS-Protection` (obsoleta).
"""
from flask import request

JSON_CSP = "default-src 'none'; frame-ancestors 'none'"


def register_security_headers(app, public_folder_url: str) -> None:
    public_prefix = f"/{public_folder_url.strip('/')}/"

    @app.after_request
    def _security_headers(response):
        if request.path.startswith(public_prefix):
            return response
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        if response.mimetype == 'application/json':
            response.headers.setdefault('Content-Security-Policy', JSON_CSP)
        return response
