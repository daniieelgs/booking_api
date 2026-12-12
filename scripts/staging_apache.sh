#!/usr/bin/env bash
# Virtualhost + proxy inverso con SSL de Apache para el entorno de pruebas del secundario (#257, docs/staging.md).
#
#   sudo scripts/staging_apache.sh install [--name booking-api-test.local] [--port 5002] [--cert FILE --key FILE]
#   sudo scripts/staging_apache.sh remove  [--name booking-api-test.local] [--purge-cert]
#        scripts/staging_apache.sh render  [--name ...] [--port ...]      (imprime el virtualhost; no necesita root ni toca nada)
#        scripts/staging_apache.sh status  [--name ...]
#
# Solo toca SUS ficheros: /etc/apache2/sites-available/<name>.conf (+ el enlace en sites-enabled) y, si no das --cert/--key, un certificado
# autofirmado propio en /etc/ssl. No modifica ningún otro virtualhost ni activa módulos (si faltan, se detiene). Antes de recargar Apache
# ejecuta `apache2ctl configtest`: si falla, deshace sus cambios y NO recarga. La recarga es graceful (no corta conexiones en curso).
#
# El virtualhost responde solo al nombre indicado (SNI/ServerName): el tráfico de los demás dominios no cambia. El proxy apunta a
# 127.0.0.1:<port>, donde escucha la API de pruebas (STAGING_BIND=127.0.0.1 por defecto).
# Certificado autofirmado: el navegador avisará hasta que lo importes como de confianza; con una CA local (p. ej. mkcert) usa --cert/--key.
set -euo pipefail

NAME="booking-api-test.local"; PORT=5002; CERT=""; KEY=""; PURGE_CERT=0
CONF_DIR="${APACHE_SITES_AVAILABLE:-/etc/apache2/sites-available}"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

cmd="${1:-}"; [ -n "$cmd" ] && shift || usage 2
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="${2:-}"; shift 2 ;;
    --port) PORT="${2:-}"; shift 2 ;;
    --cert) CERT="${2:-}"; shift 2 ;;
    --key) KEY="${2:-}"; shift 2 ;;
    --purge-cert) PURGE_CERT=1; shift ;;
    -h|--help) usage 0 ;;
    *) die "opción desconocida: $1" ;;
  esac
done
[[ "$NAME" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || die "--name no es un nombre de host válido"
[[ "$PORT" =~ ^[0-9]+$ ]] || die "--port debe ser un número"
if { [ -n "$CERT" ] && [ -z "$KEY" ]; } || { [ -z "$CERT" ] && [ -n "$KEY" ]; }; then die "--cert y --key van juntos"; fi

SITE="${NAME}.conf"
DEFAULT_CERT="/etc/ssl/certs/${NAME}.crt"
DEFAULT_KEY="/etc/ssl/private/${NAME}.key"

render() {
  local cert="${CERT:-$DEFAULT_CERT}" key="${KEY:-$DEFAULT_KEY}"
  cat <<'TEMPLATE' | sed -e "s#@NAME@#${NAME}#g" -e "s#@PORT@#${PORT}#g" -e "s#@CERT@#${cert}#g" -e "s#@KEY@#${key}#g"
# Entorno de pruebas (booking-staging): lo gestiona scripts/staging_apache.sh de booking_api. No lo edites a mano.
<VirtualHost *:443>
    ServerName @NAME@

    SSLEngine on
    SSLCertificateFile @CERT@
    SSLCertificateKeyFile @KEY@

    # Proxy hacia la API de pruebas (127.0.0.1:@PORT@). El Host original se conserva y se declara el esquema para que la API sepa que va por HTTPS.
    ProxyPreserveHost On
    RequestHeader set X-Forwarded-Proto "https"
    ProxyPass / http://127.0.0.1:@PORT@/
    ProxyPassReverse / http://127.0.0.1:@PORT@/

    ErrorLog ${APACHE_LOG_DIR}/@NAME@_error.log
    CustomLog ${APACHE_LOG_DIR}/@NAME@_access.log combined
</VirtualHost>

<VirtualHost *:80>
    ServerName @NAME@
    Redirect permanent / https://@NAME@/
</VirtualHost>
TEMPLATE
}

need_root() { [ "$(id -u)" = 0 ] || die "esto cambia /etc/apache2: ejecútalo con sudo"; }
need_apache() {
  command -v apache2ctl >/dev/null 2>&1 || die "no encuentro apache2ctl"
  local modules; modules="$(apache2ctl -M 2>/dev/null)"
  for m in proxy_module proxy_http_module ssl_module headers_module; do
    echo "$modules" | grep -q "$m" || die "falta el módulo de Apache $m (actívalo tú: a2enmod ${m%_module}); no lo activo por ti"
  done
}
reload_if_valid() {
  if apache2ctl configtest >/dev/null 2>&1; then
    systemctl reload apache2 && echo "Apache recargado (graceful)."
  else
    apache2ctl configtest >&2 || true
    return 1
  fi
}

case "$cmd" in
  render) render ;;

  status)
    if [ -f "$CONF_DIR/$SITE" ]; then echo "virtualhost $CONF_DIR/$SITE: existe"; else echo "virtualhost $SITE: no existe"; fi
    [ -L "/etc/apache2/sites-enabled/$SITE" ] && echo "activado" || echo "no activado"
    ;;

  install)
    need_root; need_apache
    [ ! -e "$CONF_DIR/$SITE" ] || die "$CONF_DIR/$SITE ya existe (usa 'remove' primero si quieres rehacerlo)"
    if [ -n "$CERT" ]; then
      [ -f "$CERT" ] && [ -f "$KEY" ] || die "no encuentro --cert/--key"
    elif [ ! -f "$DEFAULT_CERT" ]; then
      echo "Generando un certificado autofirmado para $NAME (825 días) en $DEFAULT_CERT"
      openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=${NAME}" -addext "subjectAltName=DNS:${NAME}" \
        -keyout "$DEFAULT_KEY" -out "$DEFAULT_CERT" 2>/dev/null
      chmod 600 "$DEFAULT_KEY"; chmod 644 "$DEFAULT_CERT"
    fi
    render > "$CONF_DIR/$SITE"
    a2ensite "$SITE" >/dev/null
    if ! reload_if_valid; then
      echo "La configuración de Apache no es válida: deshago los cambios y NO recargo." >&2
      a2dissite "$SITE" >/dev/null; rm -f "$CONF_DIR/$SITE"
      exit 1
    fi
    cat <<DONE

Listo: https://${NAME} -> 127.0.0.1:${PORT}.
Falta que ${NAME} resuelva a la IP de este servidor en tu DNS local, y que la API de pruebas esté levantada (scripts/staging.sh up).
Comprobación desde este servidor, sin DNS:  curl -k --resolve ${NAME}:443:127.0.0.1 https://${NAME}/health
DONE
    ;;

  remove)
    need_root
    if [ -e "$CONF_DIR/$SITE" ] || [ -L "/etc/apache2/sites-enabled/$SITE" ]; then
      a2dissite "$SITE" >/dev/null 2>&1 || true
      rm -f "$CONF_DIR/$SITE"
      reload_if_valid || echo "AVISO: configtest falla; revisa Apache a mano." >&2
    else
      echo "No existe el virtualhost $SITE: nada que quitar."
    fi
    if [ "$PURGE_CERT" = 1 ]; then rm -f "$DEFAULT_CERT" "$DEFAULT_KEY"; echo "Certificado propio borrado."; fi
    ;;

  *) usage 2 ;;
esac
