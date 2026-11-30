"""Healthcheck ligero de un worker de Celery: `python scripts/celery_ping.py <nodo> [--timeout S]` (ejemplo: `reminders@$HOSTNAME`).

Sale con 0 si el nodo contesta al ping y con 1 si no (o si Redis no responde). Es lo que ejecuta Docker en el healthcheck del
`reminder-worker`: antes se usaba `celery -A make_celery.celery inspect ping`, que **construye la aplicación Flask entera** solo
para preguntar; con el límite de CPU del contenedor tardaba 19-31 s (cerca del `timeout` de 30 s) y `autoheal` lo reiniciaba
varias veces al día sin estar roto (#179). Este script solo importa Celery y habla con el broker, así que tarda un par de segundos.

Lee `CELERY_BROKER_URL` del `.env` de la raíz (como `globals.py`, con `override=True`) o del entorno. No importa `globals`, `app` ni la
base de datos.
"""
import argparse
import os
import sys

DEFAULT_BROKER_URL = 'redis://localhost:6379/0'  # el mismo defecto que `globals.DEFAULT_CELERY_BROKER_URL`
DEFAULT_TIMEOUT = 10.0


def ping(node, broker_url=None, timeout=DEFAULT_TIMEOUT):
    """True si `node` contesta al ping del broker en `timeout` segundos."""
    from celery import Celery  # import tardío: es lo único pesado de este script
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True), override=True)  # igual que `globals.py`: el `.env` manda sobre el entorno
    app = Celery(broker=broker_url or os.getenv('CELERY_BROKER_URL', DEFAULT_BROKER_URL))
    app.conf.broker_connection_retry_on_startup = False
    app.conf.broker_connection_max_retries = 1
    replies = app.control.inspect(destination=[node], timeout=timeout).ping() or {}
    return node in replies


def main(argv=None):
    parser = argparse.ArgumentParser(description='Ping a un worker de Celery sin cargar la aplicación.')
    parser.add_argument('node', help='nombre del nodo, por ejemplo reminders@<host>')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='segundos de espera de la respuesta (10)')
    args = parser.parse_args(argv)
    try:
        ok = ping(args.node, timeout=args.timeout)
    except Exception as e:  # Redis caído, URL mala...: el contenedor no está sano
        print('ping failed: %s' % e, file=sys.stderr)
        return 1
    print('pong' if ok else 'no reply from %s' % args.node)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
