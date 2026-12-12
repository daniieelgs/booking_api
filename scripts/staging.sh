#!/usr/bin/env bash
# Entorno de PRUEBAS en el servidor secundario (#252, docs/staging.md): ensaya un despliegue completo (migraciones + código + comprobaciones)
# sobre una réplica de la BD de producción, sin tocar producción.
#
#   scripts/staging.sh check
#   scripts/staging.sh up (--age-key FILE | --sql FILE) [--allow-email a@x.es,@dominio.es] [--port 5002] [--reminders]
#                        [--keep-live] [--drain-timeout 300] [--yes]
#   scripts/staging.sh migrate         aplica docs/migrations/order.txt (dos pasadas: comprueba también que son idempotentes)
#   scripts/staging.sh verify          smoke test, recuentos antes/después, purga y ETL en seco, errores en logs
#   scripts/staging.sh mailtest --to a@x.es
#   scripts/staging.sh status
#   scripts/staging.sh down [--yes]    borra TODO lo de pruebas y restablece la API pública del secundario
#
# Qué hace `up`: (1) aparca la API pública del secundario (booking-api.ddns.net deja de responder; su worker y su Redis siguen, así que lo que haya
# en cola se entrega); (2) genera docker/.env.staging* a partir del .env del servidor pero con BD/Redis/Celery propios; (3) levanta BD y Redis de
# pruebas; (4) restaura en la BD el último dump cifrado recibido del primario (--age-key, vía promote-secondary.sh --existing) o un .sql (--sql);
# (5) aplica las migraciones; (6) levanta API, workers y beats en STAGING_PORT; (7) ejecuta `verify`.
# Producción no se toca: la BD sale de la copia de seguridad que el secundario ya tiene, y STAGING_MODE impide arrancar con algo no local.
#
# Variables: DOCKER (por defecto `docker`; en el secundario puede hacer falta `sudo docker`), LIVE_WEB (docker-web-1), LIVE_REDIS (docker-redis-1),
# BACKUPS_DIR (/home/dbbackup/incoming), SOURCE_ENV y PUBLIC_SRC (el .env y el public/ del servidor; por defecto los de la raíz del repo).
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_ROOT="$(pwd)"
DOCKER="${DOCKER:-docker}"
LIVE_WEB="${LIVE_WEB:-docker-web-1}"
LIVE_REDIS="${LIVE_REDIS:-docker-redis-1}"
BACKUPS_DIR="${BACKUPS_DIR:-/home/dbbackup/incoming}"
PROJECT="booking-staging"
COMPOSE_FILE="docker/docker-compose.staging.yml"
ENV_APP="docker/.env.staging"
ENV_DB="docker/.env.staging.db"
STATE_DIR="docker/.staging-state"
PUBLIC_SRC="${PUBLIC_SRC:-public}"
SOURCE_ENV="${SOURCE_ENV:-.env}"  # el .env real del servidor; en una copia aparte del repo, pásalo: SOURCE_ENV=/ruta/al/.env
PYTHON="${PYTHON:-python3}"
command -v "$PYTHON" >/dev/null 2>&1 || PYTHON=python

compose() { $DOCKER compose -p "$PROJECT" --env-file "$ENV_APP" -f "$COMPOSE_FILE" "$@"; }
die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "== $*"; }
env_value() { grep -E "^$1=" "$ENV_APP" | head -1 | cut -d= -f2-; }
port() { env_value STAGING_PORT; }
mysql_root() { compose exec -T database sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" '"$*"; }

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

confirm() {
  [ "${YES:-0}" = 1 ] && return 0
  read -r -p "$1 [y/N] " answer
  [[ "$answer" =~ ^[yY]$ ]] || { echo "Cancelado."; exit 1; }
}

preflight() {
  command -v $DOCKER >/dev/null 2>&1 || die "no encuentro docker (usa DOCKER='sudo docker')"
  $DOCKER info >/dev/null 2>&1 || die "no puedo hablar con el daemon de Docker"
  # Este script es del secundario. El primario se reconoce por los contenedores que solo existen en docker-compose.prod.yml (copias de seguridad
  # y autoheal). No sirve `docker-database-1`: el secundario también lo tiene (el compose de desarrollo levanta una BD local sin uso).
  if $DOCKER ps --format '{{.Names}}' | grep -Eqx 'docker-backup-1|docker-autoheal-1'; then
    die "hay contenedores de docker-compose.prod.yml (docker-backup-1 / docker-autoheal-1): esto parece el PRIMARIO. El modo de pruebas solo se usa en el secundario."
  fi
  for image in booking-base booking-flask mariadb:10.5.19 redis:7.2.4-bookworm; do
    $DOCKER image inspect "$image" >/dev/null 2>&1 || die "falta la imagen $image (./build.sh; las de mariadb y redis se descargan solas con 'docker pull')"
  done
  [ -f "$SOURCE_ENV" ] || die "no encuentro $SOURCE_ENV (el .env del servidor, del que se copian claves y ajustes)"
}

# ---------------------------------------------------------------------------------------------------------------------------------------
park_live() {
  mkdir -p "$STATE_DIR"
  if [ "$($DOCKER inspect -f '{{.State.Running}}' "$LIVE_WEB" 2>/dev/null || echo missing)" != "true" ]; then
    say "La API pública $LIVE_WEB no está en marcha: no hay nada que aparcar."
    return 0
  fi
  confirm "Parar $LIVE_WEB (la API pública del secundario, booking-api.ddns.net dejará de responder hasta 'staging.sh down')?"
  echo "$LIVE_WEB" > "$STATE_DIR/parked_web"
  $DOCKER stop "$LIVE_WEB" >/dev/null
  say "$LIVE_WEB parada. Su worker, beat y Redis siguen: lo pendiente en cola se entrega igualmente."
}

queue_report() {
  # Longitud de las colas del Redis del secundario (best effort: depende de cómo esté montado ese Redis).
  local out
  out="$($DOCKER exec "$LIVE_REDIS" sh -c 'for q in priority default reminders; do printf "%s=%s " "$q" "$(redis-cli ${REDIS_PASSWORD:+-a "$REDIS_PASSWORD"} --no-auth-warning llen $q 2>/dev/null)"; done; printf "unacked=%s" "$(redis-cli ${REDIS_PASSWORD:+-a "$REDIS_PASSWORD"} --no-auth-warning hlen unacked 2>/dev/null)"' 2>/dev/null)" || out=""
  echo "$out"
}

drain_live() {
  [ -s "$STATE_DIR/parked_web" ] || return 0
  local timeout="$1" waited=0 report
  report="$(queue_report)"
  if [ -z "$report" ]; then
    echo "AVISO: no he podido leer las colas de $LIVE_REDIS; compruébalas a mano antes de seguir (LIVE_REDIS=...)."
    return 0
  fi
  while [ "$waited" -lt "$timeout" ]; do
    report="$(queue_report)"
    if ! echo "$report" | grep -Eq '(priority|default|reminders|unacked)=[1-9]'; then
      say "Colas del secundario vacías ($report)."
      return 0
    fi
    echo "   esperando a que el worker del secundario vacíe sus colas ($report)..."
    sleep 10; waited=$((waited + 10))
  done
  echo "AVISO: tras ${timeout}s siguen pendientes tareas en el Redis del secundario ($report). No se pierden: su worker las irá entregando."
}

unpark_live() {
  if [ -s "$STATE_DIR/parked_web" ]; then
    local name; name="$(cat "$STATE_DIR/parked_web")"
    $DOCKER start "$name" >/dev/null && say "API pública $name restablecida."
    rm -f "$STATE_DIR/parked_web"
  else
    say "No había aparcado ninguna API pública (nada que restablecer)."
  fi
}

# ---------------------------------------------------------------------------------------------------------------------------------------
cmd_check() {
  preflight
  say "Docker, imágenes y .env correctos; este equipo no parece el primario."
  if [ -d "$BACKUPS_DIR" ]; then
    ls "$BACKUPS_DIR" 2>/dev/null | grep -E '^dump-.*\.sql\.gz\.age$' | sort | tail -1 | sed 's/^/   último dump: /' || true
  else
    echo "   (no veo $BACKUPS_DIR: necesitarás sudo o --sql)"
  fi
  [ -f "$ENV_APP" ] && echo "   ya existe $ENV_APP (hay un entorno de pruebas montado o a medias: 'staging.sh status' / 'down')" || true
  echo "   API pública: $LIVE_WEB $($DOCKER inspect -f '{{.State.Status}}' "$LIVE_WEB" 2>/dev/null || echo 'no existe')"
  echo "   colas del secundario: $(queue_report)"
}

cmd_up() {
  local age_key="" sql_file="" allow="" port=5002 reminders="" keep_live=0 drain=300
  while [ $# -gt 0 ]; do
    case "$1" in
      --age-key) age_key="${2:-}"; shift 2 ;;
      --sql) sql_file="${2:-}"; shift 2 ;;
      --allow-email) allow="${2:-}"; shift 2 ;;
      --port) port="${2:-}"; shift 2 ;;
      --reminders) reminders="--reminders"; shift ;;
      --keep-live) keep_live=1; shift ;;
      --drain-timeout) drain="${2:-}"; shift 2 ;;
      --yes) YES=1; shift ;;
      *) die "opción desconocida: $1" ;;
    esac
  done
  [ -n "$age_key" ] || [ -n "$sql_file" ] || die "indica el origen de la BD: --age-key FILE (último dump cifrado) o --sql FILE"
  [ -z "$age_key" ] || [ -f "$age_key" ] || die "no existe la clave age $age_key"
  [ -z "$sql_file" ] || [ -f "$sql_file" ] || die "no existe $sql_file"
  [[ "$port" =~ ^[0-9]+$ ]] || die "--port debe ser un número"
  [ ! -e "$ENV_APP" ] || die "ya existe $ENV_APP: hay un entorno de pruebas montado. Usa 'staging.sh status' o 'staging.sh down'."
  preflight
  $DOCKER ps --format '{{.Ports}}' | grep -q ":${port}->" && die "el puerto $port ya está publicado por otro contenedor (--port)"

  if [ "$keep_live" = 0 ]; then
    park_live
    drain_live "$drain"
  fi

  say "Generando $ENV_APP y $ENV_DB (BD, Redis y Celery propios; el resto, copiado del $SOURCE_ENV del servidor)"
  "$PYTHON" scripts/staging_env.py --source "$SOURCE_ENV" --out "$ENV_APP" --db-out "$ENV_DB" --allow-email "$allow" --port "$port" $reminders
  if [ -z "$allow" ]; then
    echo "   (sin --allow-email: NO se entregará ningún email; para ver llegar uno, añade tu dirección)"
  fi

  say "Levantando la BD y Redis de pruebas"
  compose up -d --wait database redis

  say "Copiando las imágenes públicas a un volumen propio (la API de pruebas no escribe en las reales)"
  if [ -d "$PUBLIC_SRC" ]; then
    $DOCKER run --rm -v "${PROJECT}_staging-public":/dst -v "$(cd "$PUBLIC_SRC" && pwd)":/src:ro booking-base sh -c 'cp -a /src/. /dst/'
  else
    echo "   (no veo $PUBLIC_SRC: la API de pruebas arrancará sin imágenes públicas; indica PUBLIC_SRC=/ruta/al/public)"
  fi

  local db_container
  db_container="$(compose ps -q database | head -1)"
  [ -n "$db_container" ] || die "no encuentro el contenedor de la BD de pruebas"
  db_container="$($DOCKER inspect -f '{{.Name}}' "$db_container" | sed 's#^/##')"

  if [ -n "$age_key" ]; then
    say "Restaurando el último dump cifrado (y sus binlogs) en $db_container"
    ./scripts/promote-secondary.sh --existing --name "$db_container" --env-file "$ENV_DB" --age-key "$age_key" \
      --backups-dir "$BACKUPS_DIR" --yes
  else
    say "Restaurando $sql_file en $db_container"
    case "$sql_file" in
      *.gz) gunzip -c "$sql_file" ;;
      *) cat "$sql_file" ;;
    esac | $DOCKER exec -i "$db_container" sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD"'
  fi

  snapshot_counts before
  cmd_migrate
  say "Levantando API, workers y beats de pruebas"
  compose up -d
  say "Esperando a que la API responda en el puerto $(port)"
  local ok=0
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 5 "http://localhost:$(port)/health" >/dev/null 2>&1; then ok=1; break; fi
    sleep 3
  done
  [ "$ok" = 1 ] || { compose logs --tail 40 web; die "la API de pruebas no responde; mira los logs de arriba (compose -p $PROJECT logs web)"; }
  cmd_verify || true
  cat <<EOF

=== Entorno de pruebas listo ===
  API:       http://127.0.0.1:$(port) (solo desde este servidor; para el navegador, pon delante tu proxy inverso, docs/staging.md)
  BD:        contenedor ${PROJECT}-database-1 (sin puerto publicado); mysql: scripts/staging.sh status
  Emails:    solo se entregan a: ${allow:-nadie}
  Apagarlo:  scripts/staging.sh down    (borra la BD, Redis y todo lo de pruebas y restablece la API pública)
EOF
}

TABLES="booking local worker service client reminder session_token"

snapshot_counts() {
  local name="$1" t out=""
  mkdir -p "$STATE_DIR"
  for t in $TABLES; do
    c="$(mysql_root "-N -e 'SELECT COUNT(*) FROM $t'" 2>/dev/null | tr -d '\r' || true)"
    out="$out$t=${c:-n/a}"$'\n'
  done
  printf '%s' "$out" > "$STATE_DIR/counts_$name"
  say "Recuentos ($name): $(tr '\n' ' ' < "$STATE_DIR/counts_$name")"
}

apply_sql_file() {
  local file="$1" started=$SECONDS output rc=0
  output="$(mysql_root "" < "docs/migrations/$file" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    # La FK de reminders-M3 es la única sentencia no idempotente: si ya existe devuelve errno 121.
    if echo "$output" | grep -q 'errno: 121'; then
      echo "   $file: ya estaba aplicada (FK existente, se ignora)"
      return 0
    fi
    echo "$output" >&2
    return 1
  fi
  echo "   $file ($((SECONDS - started)) s)"
}

cmd_migrate() {
  [ -f "$ENV_APP" ] || die "no hay entorno de pruebas (staging.sh up)"
  local pass file
  for pass in 1 2; do
    say "Migraciones, pasada $pass de 2$([ "$pass" = 2 ] && echo ' (idempotencia: no debe cambiar nada ni fallar)')"
    while IFS= read -r file; do
      case "$file" in ''|'#'*) continue ;; esac
      apply_sql_file "$file" || die "falló $file"
    done < docs/migrations/order.txt
    # El usuario de la API necesita acceso al almacén (cabecera de warehouse-M1-schema.sql).
    mysql_root "-e \"GRANT SELECT, INSERT, UPDATE, DELETE ON booking_dw.* TO '\$MYSQL_USER'@'%'; FLUSH PRIVILEGES;\"" >/dev/null
  done
}

cmd_verify() {
  [ -f "$ENV_APP" ] || die "no hay entorno de pruebas (staging.sh up)"
  local failed=0 url="http://localhost:$(port)" version
  version="$(grep -E "^VERSION = " globals.py | head -1 | sed "s/.*'\(.*\)'.*/\1/")"
  say "Smoke test"
  local worker="${PROJECT}-worker-1" rworker="${PROJECT}-reminder-worker-1"
  local expect_rem="off"; [ "$(env_value REMINDER_ENABLED)" = "True" ] && expect_rem="on"
  bash ./scripts/smoke_test.sh --url "$url" --expect-version "$version" --worker "$worker" --reminder-worker "$rworker" --expect-reminders "$expect_rem" \
    $([ "$DOCKER" != "docker" ] && echo "--sudo") || failed=1

  say "La API se declara entorno de pruebas"
  if curl -sI --max-time 10 "$url/health" | tr -d '\r' | grep -qi '^x-environment: staging'; then echo "  ok   cabecera X-Environment: staging"; else echo "  FAIL falta X-Environment: staging"; failed=1; fi

  snapshot_counts after
  say "Comparando recuentos antes/después de migrar (las migraciones son aditivas: no debe cambiar ninguna tabla existente)"
  local t b a
  for t in booking local worker service session_token; do
    b="$(grep "^$t=" "$STATE_DIR/counts_before" 2>/dev/null | cut -d= -f2)"; a="$(grep "^$t=" "$STATE_DIR/counts_after" | cut -d= -f2)"
    if [ -n "$b" ] && [ "$b" != "$a" ]; then
      # session_token puede variar por logins de las pruebas; el resto no.
      [ "$t" = "session_token" ] && echo "  nota $t: $b -> $a" || { echo "  FAIL $t: $b -> $a"; failed=1; }
    else
      echo "  ok   $t: ${a:-n/a}"
    fi
  done

  say "Rellenado de clientes, purga y ETL en seco (no escriben)"
  compose exec -T -e LOG_STDOUT=0 web python scripts/backfill_clients.py --dry-run | sed 's/^/   /' || failed=1
  compose exec -T -e LOG_STDOUT=0 web python scripts/purge.py --dry-run | sed 's/^/   /' || failed=1
  compose exec -T -e LOG_STDOUT=0 web python scripts/warehouse_etl.py --dry-run | sed 's/^/   /' || failed=1

  say "Errores en los logs de los contenedores de pruebas"
  local errors
  errors="$(compose logs --no-color 2>&1 | grep -E '"level":"(ERROR|CRITICAL)"|Traceback' | head -20 || true)"
  if [ -n "$errors" ]; then echo "$errors" | cut -c1-300 | sed 's/^/   /'; echo "  FAIL hay errores en los logs"; failed=1; else echo "  ok   sin errores"; fi

  if [ "$failed" = 0 ]; then echo "VERIFY OK"; else echo "VERIFY CON FALLOS"; fi
  return "$failed"
}

cmd_mailtest() {
  [ "${1:-}" = "--to" ] && [ -n "${2:-}" ] || die "uso: staging.sh mailtest --to a@x.es"
  compose exec -T -e LOG_STDOUT=0 web python scripts/staging_mailtest.py --to "$2"
}

cmd_status() {
  if [ ! -f "$ENV_APP" ]; then echo "No hay entorno de pruebas montado."; else
    compose ps
    echo "API de pruebas: http://localhost:$(port)  | emails a: $(env_value STAGING_EMAIL_ALLOWLIST)"
  fi
  echo "API pública ($LIVE_WEB): $($DOCKER inspect -f '{{.State.Status}}' "$LIVE_WEB" 2>/dev/null || echo 'no existe')$([ -s "$STATE_DIR/parked_web" ] && echo ' (aparcada por staging.sh)')"
  echo "Colas del secundario: $(queue_report)"
}

cmd_down() {
  while [ $# -gt 0 ]; do case "$1" in --yes) YES=1; shift ;; *) die "opción desconocida: $1" ;; esac; done
  if [ -f "$ENV_APP" ]; then
    confirm "Borrar el entorno de pruebas (contenedores, BD restaurada, Redis, volúmenes y ficheros $ENV_APP*)? Producción no se toca."
    compose down -v --remove-orphans
    rm -f "$ENV_APP" "$ENV_DB"
    rm -rf "$STATE_DIR/counts_before" "$STATE_DIR/counts_after"
  else
    echo "No hay entorno de pruebas montado."
  fi
  unpark_live
  rmdir "$STATE_DIR" 2>/dev/null || true
}

case "${1:-}" in
  check) shift; cmd_check "$@" ;;
  up) shift; cmd_up "$@" ;;
  migrate) shift; cmd_migrate "$@" ;;
  verify) shift; cmd_verify "$@" ;;
  mailtest) shift; cmd_mailtest "$@" ;;
  status) shift; cmd_status "$@" ;;
  down) shift; cmd_down "$@" ;;
  -h|--help|help|'') usage 0 ;;
  *) usage 2 ;;
esac
