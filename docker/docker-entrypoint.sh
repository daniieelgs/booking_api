#!/bin/bash

set -e

if [ -f /app/.env ]; then
    # Convertir formato de línea de CRLF a LF si es necesario
    sed -i 's/\r$//' /app/.env 2>/dev/null || true
    set -a
    . /app/.env
    set +a
fi

# Exportar variables necesarias para envsubst
export PORT SSL_CERT_FILE SSL_KEY_FILE SERVER_NAME

# Generar el archivo de configuración de Apache a partir de la plantilla
APACHE_CONF=/etc/apache2/sites-available/000-default.conf
envsubst '$SSL_CERT_FILE $SSL_KEY_FILE $SERVER_NAME' < /app/apache-flask.conf.template > "$APACHE_CONF"

# Ajustes opcionales de concurrencia y tamaño (solo enteros; si no, se queda el valor de la plantilla). Ver docs/rate-limits.md.
ajustar() {  # ajustar <valor> <patrón de línea> <prefijo del número>
    if [[ "$1" =~ ^[0-9]+$ ]]; then
        sed -i -E "/$2/ s/($3)[0-9]+/\1$1/" "$APACHE_CONF"
    fi
}
ajustar "${WSGI_PROCESSES:-}" '^ *WSGIDaemonProcess' 'processes='
ajustar "${WSGI_THREADS:-}" '^ *WSGIDaemonProcess' 'threads='
ajustar "${WSGI_QUEUE_TIMEOUT:-}" '^ *WSGIDaemonProcess' 'queue-timeout='
ajustar "${WSGI_LISTEN_BACKLOG:-}" '^ *WSGIDaemonProcess' 'listen-backlog='
ajustar "${MAX_UPLOAD_BYTES:-}" '^ *LimitRequestBody' 'LimitRequestBody '

# Habilitar módulos necesarios de Apache
a2enmod ssl
a2enmod headers
a2enmod rewrite
a2enmod wsgi
a2enmod reqtimeout

if [ "$FLASK_ENV" = "production" ]; then
    # Iniciar Apache en primer plano
    exec apachectl -D FOREGROUND
elif [ "${WEB_SERVER:-}" = "gunicorn" ] && command -v gunicorn >/dev/null 2>&1; then
    # Servidor WSGI con concurrencia fija (el secundario, que recibe tráfico real). `flask run` abre un hilo por petición, sin tope.
    exec gunicorn wsgi:application --bind "0.0.0.0:${PORT}" --worker-class gthread \
        --workers "${GUNICORN_WORKERS:-2}" --threads "${GUNICORN_THREADS:-8}" --backlog "${GUNICORN_BACKLOG:-64}" --worker-connections "${GUNICORN_CONNECTIONS:-100}" \
        --timeout "${GUNICORN_TIMEOUT:-60}" --graceful-timeout 20 --keep-alive 5 --no-control-socket
else
    if [ "${WEB_SERVER:-}" = "gunicorn" ]; then
        echo "WEB_SERVER=gunicorn pero gunicorn no está en la imagen (reconstruye con ./build.sh): arranca flask run" >&2
    fi
    # Ejecutar el servidor de desarrollo de Flask
    exec flask run --host=0.0.0.0 --port=${PORT}
fi
