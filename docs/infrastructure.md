# Infraestructura

Dos servidores, mismo código, ambos leen y escriben en la **misma MariaDB (en el primario)**. Los datos de acceso (destinos SSH, rutas, qué puede hacer cada cuenta) son privados: `.claude/servers.local.md` (ignorado por git; plantilla `.claude/servers.example.md`). El runbook de producción (comandos, logs, comprobaciones de salud) está en el agente `booking-api-ops` (`.claude/agents/booking-api-ops.md`).

| | Primario `booking-api.es` | Secundario `booking-api.ddns.net` |
|---|---|---|
| Rol | API principal + la base de datos | Respaldo cuando el primario está caído o una reserva devuelve 500; el frontend envía entonces un informe a `POST /api/v1/report/fallback` |
| Stack | Docker Compose prod: `web` (`booking-flask`, Apache + mod_wsgi, termina SSL), `database` (`mariadb:10.5.19`), `worker` + `beat` (`booking-base`, Celery), `reminder-worker` + `reminder-beat` (recordatorios, aislados), `redis` (`redis:7.2.4-bookworm`), `backup`, `autoheal` | Docker; `web` en el puerto 5001 (gunicorn con `WEB_SERVER=gunicorn`; si no, `flask run`), su propio worker/beat de Celery (más `reminder-worker`/`reminder-beat`) y su propio Redis, BD = puerto publicado del primario |
| Rama desplegada | `master` | `develop` |

**Una rama por servidor (a propósito):** el primario ejecuta siempre `master`; el secundario, siempre `develop`. Los cambios llegan al secundario por `develop` y al primario por `master`, así que mantén ambas ramas alineadas (merge de `master` a `develop` tras los hotfixes, de `develop` a `master` en las releases) y vuelve a desplegar el secundario tras cada alineación. El secundario puede ir por detrás de `master`: compruébalo antes de asumir paridad.

El secundario es un servidor personal del dueño con servicios confidenciales ajenos al proyecto: trátalo con mínimo privilegio.

## Primario (producción)
- Proyecto Compose `docker` (carpeta `docker/`), ficheros `docker/docker-compose.prod.yml`, ejecutados desde la raíz del repo con `--env-file ./docker/.env`. Contenedores `docker-web-1`, `docker-worker-1`, etc. Solo está instalado Compose v2 (`docker compose`).
- El código está montado por bind como `/app` en todos los contenedores, así que `git pull` cambia los ficheros en vivo pero los procesos siguen con el código antiguo: reinicia lo que haya cambiado. Reconstruye las imágenes (`./build.sh`) solo cuando cambien `Dockerfile.*` o `requirements.txt`.
- Puertos publicados: web 443, MariaDB 3307 (lo necesita el secundario). Redis no se publica.
- Redis es el broker/result backend de Celery y el almacén del lock de reservas: corre con AOF + `--maxmemory-policy noeviction`, contraseña y un volumen con nombre (`redis-data`). No debe perder ni expulsar datos.
- El servicio de BD de prod corre con binlogs activados para recuperación a un punto en el tiempo (ver `docs/db-backups.md`).
- `docker/Dockerfile.base` fija la distribución (`slim-bookworm`, #323): el `mod_wsgi` de Debian tiene que usar el mismo Python que la app. Al cambiar de imagen base, comprueba en local que Apache sirve `/health` antes de desplegar.
- `docker-entrypoint.sh` va **dentro de la imagen**: un cambio en él requiere `./build.sh`. `apache-flask.conf.template` se lee del repo: basta reiniciar `web`.
- Los logs de los contenedores rotan (5 × 20 MB). La rotación se aplica al recrear el contenedor (`up -d`), incluidos la BD y Redis: hazlo en una ventana de poca carga.

## Secundario
- Docker allí es el paquete snap (el socket `/var/run/docker.sock` es `root:docker`; el snap asigna ese grupo cada vez que arranca `dockerd`, así que no debería hacer falta ningún `chgrp` manual; si alguna vez aparece `root root`, ejecuta `sudo snap disable docker && sudo snap enable docker`, que reinicia todos los contenedores de ese host).
- Arranca el stack con el fichero de entorno propio del secundario, **no** con `docker/.env` (ese es la config de prod: Apache/SSL, puerto 442, y deja el contenedor web en bucle de caídas): `docker compose --env-file ./docker/.env2 -f ./docker/docker-compose.yml up -d` (`PORT=5001`, `FLASK_ENV=development`, `REDIS_PORT=6378`, más `REDIS_PASSWORD`, que también debe estar en `.env` y dentro de `CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND`).
- El tráfico público llega por el 443 (un proxy frontal); el puerto 5001 no es accesible desde fuera.
- **`FLASK_DEBUG=0` en cualquier servidor accesible** (en el `.env` de la raíz y en el fichero de entorno de Compose). Comprobación tras desplegar: `/swagger-ui` y `/openapi.json` deben dar `404`. El entorno del contenedor no se relee con `restart`: tras cambiar el fichero de Compose, `up -d`.
- El Apache del sistema hace de proxy inverso y añade `X-Forwarded-For`: pon `TRUSTED_PROXIES=1` en el `.env` de la raíz del repo (la app lo lee de ahí vía `load_dotenv`; `docker/.env2` solo alimenta a Compose) y reinicia `web`, `worker`, `beat` y los de recordatorios, para que los logs registren la IP real del cliente (el primario lleva `0`: su Apache va dentro del contenedor y no hay proxy delante). Ver `docs/logging.md`.
- Otros proyectos ajenos comparten ese daemon de Docker: toca solo contenedores llamados `docker-*`; nunca reinicies el snap ni otros proyectos compose.
- Tiene su **propio** Redis, así que el lock de reservas no abarca ambos servidores; solo lo hace la comprobación de solapes en BD (registrado en el backlog).
- **Servidor web:** `WEB_SERVER=gunicorn` en `docker/.env2` (concurrencia fija, `docs/rate-limits.md`); necesita las imágenes reconstruidas y `up -d`. Si la imagen no tiene gunicorn, arranca `flask run` y lo avisa en el log.
- **Topes en el Apache del sistema** (se comparte con otros proyectos: no está en el repo, requiere `sudo`). Dentro del `<VirtualHost *:443>` de `/etc/apache2/sites-enabled/booking-api.conf`:

  ```apache
  LimitRequestBody 16777216
  ProxyTimeout 60
  <IfModule mod_reqtimeout.c>
      RequestReadTimeout header=10-30,MinRate=500 body=20,MinRate=500
  </IfModule>
  ```

  y aplica con `sudo apachectl configtest && sudo systemctl reload apache2` (**reload, nunca restart**). `mod_reqtimeout` suele estar activo (`sudo a2enmod reqtimeout` si no).

### Acceso Docker restringido para el desarrollador del proyecto (secundario)
La cuenta del desarrollador no tiene grupo `docker` ni sudo general. Ejecuta `sudo booking-docker <acción>`, un wrapper propiedad de root (`/usr/local/bin/booking-docker`, permitido por `/etc/sudoers.d/booking-docker`) que solo acepta `ps` (lista los contenedores `docker-*` de este proyecto), `logs <contenedor> [1-2000 líneas]` y `restart <contenedor>` (solo `docker-web-1`, `docker-worker-1`, `docker-beat-1`). Todo lo demás se rechaza; los nombres de contenedor son una lista cerrada. **Estos dos ficheros viven solo en el secundario y no están en el repo a propósito**; si cambian los nombres de contenedor o la ruta del proyecto, edita el wrapper allí con `sudo`.

## Compresión de las respuestas JSON (#308)

Las respuestas `application/json` van comprimidas con gzip (un mes de reservas: ~520 kB → ~40 kB, unos 6 ms de CPU). Solo se comprime si el cliente manda `Accept-Encoding: gzip`, que es lo que hacen todos los navegadores; los demás reciben el JSON sin comprimir. El frontend no cambia.

- **Primario:** viene de `apache-flask.conf.template` (se regenera al arrancar el contenedor `web`): basta `git pull` y reiniciar `web`.
- **Secundario:** el Apache del sistema es el que responde y se comparte con otros proyectos, así que **no está en el repo** y requiere `sudo`. Añade dentro del `<VirtualHost *:443>` de `/etc/apache2/sites-enabled/booking-api.conf`:

  ```apache
  <IfModule mod_deflate.c>
      AddOutputFilterByType DEFLATE application/json
  </IfModule>
  ```

  y aplica con `sudo apachectl configtest && sudo systemctl reload apache2` (**reload, nunca restart**: reiniciaría los demás sitios). `mod_deflate` ya está cargado.
- **Comprobar:** `curl -s -o /dev/null -D - -H 'Accept-Encoding: gzip' https://<api>/api/v1/booking/status | grep -i content-encoding` debe dar `content-encoding: gzip`.
- **Deshacer:** quitar el bloque y reiniciar `web` (primario) o recargar Apache (secundario).

## Recordatorios de reserva: contenedores aislados

Los recordatorios (#133; runbook en [`reminders.md`](reminders.md)) corren en **dos contenedores propios**, `reminder-worker` y `reminder-beat` (imagen `booking-base`, sin reconstruir nada), para que un fallo o una ráfaga de recordatorios no toque a las reservas ni a sus emails. Mismo Redis y misma MariaDB, pero:

- **Cola propia `reminders`.** `reminder-worker` consume solo `reminders` (`-Q reminders`, nodo `reminders@<host>`); el `worker` de siempre sigue consumiendo solo `priority,default` y nunca recibe un recordatorio. Las tareas `reminder_sweep` y `send_reminder_task` se enrutan a esa cola en su definición (`celery_app/tasks.py`).
- **Calendario propio.** `reminder-beat` arranca desde `make_celery_reminders.py`, cuyo calendario contiene **solo** el barrido (`reminder_sweep`, cada `REMINDER_SWEEP_MINUTES`); el calendario de `create_app()` conserva solo lo de siempre (`daily_worker`, el backup). Así dos beats nunca programan la misma tarea y cada uno guarda su estado en su fichero (el de recordatorios en `/tmp`, no en `/app`). Con `REMINDER_ENABLED=false` el calendario queda vacío: el beat arranca y no programa nada.
- **Recursos acotados.** `reminder-worker`: concurrencia 2, `--prefetch-multiplier=1`, `--max-memory-per-child` 256 MB, 0,5 CPU y 768 MB; `reminder-beat`: 0,25 CPU y 256 MB. **Pool de BD pequeño** por proceso (`DB_POOL_SIZE`/`DB_MAX_OVERFLOW` en el compose: 2+1 el worker, 1+0 el beat) para no quitar conexiones a la BD compartida. Además el barrido corre en `READ COMMITTED` con `max_statement_time` (`REMINDER_DB_STATEMENT_TIMEOUT_S`).
- **Healthcheck ligero.** El healthcheck del `reminder-worker` (solo en prod, donde `autoheal` actúa) ejecuta `scripts/celery_ping.py reminders@$HOSTNAME` en vez de `celery -A make_celery.celery inspect ping`: este último construye la app Flask entera y con 0,5 CPU tardaba casi el `timeout`, con lo que `autoheal` reiniciaba un contenedor sano (#179). `timeout` de 60 s.
- **`/health` no los cuenta.** Para decidir si el worker de emails está vivo, `/health` ignora los nodos `reminders@...` (`REMINDER_WORKER_NAME`): con el de recordatorios caído la API sigue en `ok`, y con el de emails caído pasa a `degraded` aunque el de recordatorios conteste. El estado de los recordatorios se vigila con los avisos del barrido en el log (`grep "Reminder alert"`), `scripts/reminder_review.py` (`due_now`, `sending_expired`) y, tras cada despliegue, `scripts/smoke_test.sh --reminder-worker docker-reminder-worker-1 --expect-reminders on|off` (valor de `REMINDER_ENABLED` de ese servidor y ping del worker): ver `reminders.md`.
- **Por servidor.** Ambos servidores arrancan los dos contenedores (están en `docker-compose.prod.yml` y en `docker-compose.yml`). `REMINDER_ENABLED` va en el `.env` de cada servidor: `true` solo en el **primario**, cuando se active; en el **secundario**, `false` (su beat no programa nada; aunque ambos barrieran, la `UNIQUE` y el claim de la fila en BD evitan duplicados). Cambiarlo exige reiniciar `reminder-beat` (se lee al arrancar), el `reminder-worker` y la web.

**Despliegue y reinicios.** Como el código está montado por bind, tras un `git pull` hay que reiniciar lo que cambie: `docker compose ... restart reminder-worker reminder-beat` (y `web`, `worker`, `beat` si cambió código compartido, como las plantillas de email). La primera vez, `docker compose ... up -d reminder-worker reminder-beat` (`booking-base` ya existe). Para parar solo los recordatorios, sin tocar nada más: `docker compose ... stop reminder-worker reminder-beat` (las reservas y sus emails siguen; los mensajes encolados esperan en Redis). En el secundario, el wrapper `booking-docker` (que vive solo allí) tiene una lista cerrada de contenedores: añade `docker-reminder-worker-1` y `docker-reminder-beat-1` a `restart` y `logs` si quieres operarlos con la cuenta del desarrollador.

**Redis compartido.** La cola `reminders` usa el mismo Redis (`noeviction`, 256 MB): una ráfaga de recordatorios ocupa memoria, pero no puede retrasar a la cola `priority`, que es otra lista y la consume otro worker. Longitud de la cola: `redis-cli -a "$REDIS_PASSWORD" -n <db del broker> LLEN reminders`. La caché de la API `/stats` (claves `stats:*`, TTL de 5 minutos) también vive en este Redis y, con `noeviction`, un Redis lleno rechazaría hasta el encolado de emails: está acotada por tamaño y TTL, pero sin tope de entradas; ver «Riesgos y límites conocidos» en [`stats-api.md`](stats-api.md) y #265 (Redis propio para cachés).

## Endpoint de salud
`GET /health` devuelve solo `{"status": ...}` (siempre HTTP 200): `ok` (base de datos, Redis y un worker de Celery de la cola de emails responden; el worker de recordatorios no cuenta), `degraded` (worker caído: las reservas funcionan, los emails se retrasan), `error` (Redis caído: no hay reservas) o `critical` (base de datos caída); gana el peor fallo (`helpers/HealthController.py`; el ping al worker se cachea `HEALTH_CACHE_SECONDS`=10 s, timeout `HEALTH_WORKER_TIMEOUT`=1 s, y la respuesta entera como mucho 3 s por proceso). `GET /version` devuelve `VERSION` de `globals.py`.

## Ficheros Compose
`docker/docker-compose.yml` (dev, lo usa también el secundario), `docker/docker-compose.prod.yml`, `docker/docker-compose.test.yml` (nivel de tests con servicios reales), `docker/docker-compose.staging.yml` (entorno de pruebas aislado en el secundario con una réplica de la BD: [`staging.md`](staging.md)). Construye las imágenes con `./build.sh` o `./build.ps1`.

## Monitorización de disponibilidad (Uptime Kuma)
Un Uptime Kuma (en el servidor del secundario) consulta el `/health` de cada API. Toda parada voluntaria de una API (ensayo en STAGING, despliegue o reinicio) debe declararse antes como **mantenimiento** con el MCP `uptime-kuma`, o Kuma la contará como caída y notificará: procedimiento, límites y puesta en marcha en [`uptime-kuma.md`](uptime-kuma.md).
