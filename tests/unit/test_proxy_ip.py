"""IP del cliente detrás de un proxy inverso (#216): solo se confía en X-Forwarded-For con TRUSTED_PROXIES > 0."""
import unittest
from unittest import mock

from flask import Flask, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix

import app as app_module


def build(hops):
    """Reproduce el montaje de create_app() con `hops` proxies de confianza."""
    flask_app = Flask(__name__)

    @flask_app.get('/ip')
    def ip():
        return jsonify(ip=request.remote_addr)

    with mock.patch.object(app_module, 'TRUSTED_PROXIES', hops):
        if app_module.TRUSTED_PROXIES > 0:
            flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=app_module.TRUSTED_PROXIES, x_proto=0, x_host=0, x_port=0, x_prefix=0)
    return flask_app


class TestClientIp(unittest.TestCase):

    def get_ip(self, hops, forwarded=None):
        headers = {'X-Forwarded-For': forwarded} if forwarded else {}
        return build(hops).test_client().get('/ip', headers=headers, environ_overrides={'REMOTE_ADDR': '10.0.0.1'}).get_json()['ip']

    def test_without_trusted_proxies_the_header_is_ignored(self):
        # Primario: Apache termina SSL en el propio contenedor; cualquier X-Forwarded-For lo manda el cliente
        self.assertEqual(self.get_ip(0, '6.6.6.6'), '10.0.0.1')

    def test_with_one_proxy_the_entry_added_by_the_proxy_wins_over_a_forged_one(self):
        # Secundario: Apache del sistema añade la IP real al final; lo que el cliente puso antes no cuenta
        self.assertEqual(self.get_ip(1, '6.6.6.6, 203.0.113.9'), '203.0.113.9')

    def test_with_one_proxy_and_no_header_it_falls_back_to_the_connection(self):
        self.assertEqual(self.get_ip(1), '10.0.0.1')
