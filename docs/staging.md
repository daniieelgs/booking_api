# Entorno de pruebas (staging) en el secundario

Ensayo de un despliegue completo (migraciones SQL, código nuevo, purga, ETL, recordatorios) sobre **una réplica de la BD de producción**, sin tocar
producción. Se levanta en el servidor secundario, se prueba y se borra. Issue #252. Todo lo maneja `scripts/staging.sh`.

## Qué garantiza

| Riesgo | Cómo se evita |
|---|---|
| Escribir en la BD real | La BD de pruebas es una **restauración** de la última copia de seguridad que el secundario ya recibe (`docs/db-backups.md`): producción no se consulta ni se conecta. Los contenedores reciben `docker/.env.staging` encima de `/app/.env` (si no, `globals.py`, que carga el `.env` con `override=True`, usaría el del servidor, que apunta al primario) y viven en un proyecto Compose propio (`booking-staging`): otra red, otros volúmenes, sin puertos de BD/Redis publicados. |
| Que una configuración mal montada acabe apuntando fuera | `STAGING_MODE=1`: si la BD, Redis, el broker de Celery o el almacén no son locales (`database`, `redis`), **ningún proceso arranca** (`helpers/StagingGuard.py`). Además `booking-api.es` resuelve a `127.0.0.1` dentro de los contenedores. |
| Escribir a clientes reales | Los datos y los ajustes SMTP son los reales, así que `send_mail` solo entrega a `STAGING_EMAIL_ALLOWLIST` (direcciones o `@dominio`); el resto se descarta con el evento `email.staging_blocked`. Sin lista, no sale ningún email. Recordatorios (`REMINDER_ENABLED`), purga (`PURGE_ENABLED`) y la subida de logs a la API de backup van apagados. |
| Mezclar el entorno de pruebas con el real | Toda respuesta lleva `X-Environment: staging`; logs en `tmpfs`; las imágenes públicas se copian a un volumen propio. |
| Perder emails o colas pendientes | `up` **solo para la API pública** del secundario (`docker-web-1`): su worker, su beat y su Redis siguen, así que lo que hubiera en cola se entrega igualmente; `up` espera a que las colas se vacíen (`--drain-timeout`). El Redis de pruebas es nuevo y nada lo mezcla con el del secundario. |
| Ejecutarlo en el primario | `staging.sh` se niega si ve `docker-backup-1` o `docker-autoheal-1`, contenedores que solo existen en el compose del primario (el secundario también tiene un `docker-database-1`, sin uso: no sirve como señal). |

## Uso

Desde la raíz del repo en el **secundario**, rama `develop` (o la que se quiera ensayar) ya con `git pull`. La copia cifrada la lee el usuario `dbbackup` y
la clave privada `age` **no vive en ningún servidor**: tráela tú y bórrala al acabar.

```bash
scripts/staging.sh check                       # solo mira: imágenes, último dump, estado de la API pública y de las colas
sudo -E scripts/staging.sh up --age-key /ruta/age_key.txt --allow-email tu@correo.es      # o: DOCKER="sudo docker"
scripts/staging.sh status
scripts/staging.sh mailtest --to tu@correo.es  # un email de prueba por el SMTP real de un local
scripts/staging.sh verify                      # repetir las comprobaciones cuando quieras
scripts/staging.sh down                        # borra todo lo de pruebas y vuelve a arrancar la API pública
```

`up` hace, en este orden: aparca `docker-web-1` y espera a que se vacíen las colas → genera `docker/.env.staging*` (el `.env` del servidor sin lo que apunta
fuera, con contraseñas nuevas al azar) → levanta BD y Redis → restaura el último dump y sus binlogs cerrados (`promote-secondary.sh --existing`; se niega si la
BD de pruebas no está vacía) → apunta los recuentos → **migra** → levanta API, workers y beats → `verify`. `--sql FILE` sustituye a `--age-key` para cargar un
volcado en claro (pruebas en local); `--keep-live` no toca la API pública; `--reminders` enciende los recordatorios (solo con una lista de emails permitidos).

Opciones y variables: `scripts/staging.sh --help`. Si algo falla a medias, la API pública puede quedar aparcada: `scripts/staging.sh down` la restablece.

### Desde una copia aparte del repo (recomendado en el secundario)

El `docker-compose` del secundario monta su carpeta del repo (`..:/app`) en los contenedores vivos: un `git checkout` o `git pull` ahí cambia el código bajo
una API que está sirviendo. Para ensayar sin tocar nada de eso, clona el repo **al lado** y apunta el script al `.env` y al `public/` reales (solo se leen):

```bash
cd /home/daniieelgs/booking/backend
git clone --branch develop https://github.com/daniieelgs/booking_api.git booking_api_staging   # o la rama que quieras ensayar
cd booking_api_staging
export SOURCE_ENV=/home/daniieelgs/booking/backend/booking_api/.env PUBLIC_SRC=/home/daniieelgs/booking/backend/booking_api/public
sudo -E scripts/staging.sh up --age-key /ruta/age_key.txt --allow-email tu@correo.es
```

Al acabar (`down`), borra esa carpeta si no la vas a reutilizar.

### Acceso

La API escucha en `STAGING_PORT` (5002) **solo en `127.0.0.1`**: nada la ve desde fuera del servidor salvo a través del Apache. `booking-api.ddns.net` no
responde mientras dura el ensayo (la API pública está parada) y no hay reenvío de puertos hacia pruebas.

**Virtualhost con SSL en el Apache del secundario** (`scripts/staging_apache.sh`, una sola vez; sigue valiendo para los ensayos siguientes):

```bash
scripts/staging_apache.sh render                 # ver el virtualhost que se instalaría (no toca nada)
sudo scripts/staging_apache.sh install           # booking-api-test.local -> 127.0.0.1:5002, SSL, http -> https
curl -k --resolve booking-api-test.local:443:127.0.0.1 https://booking-api-test.local/health   # comprobar sin DNS (con el entorno levantado)
sudo scripts/staging_apache.sh remove [--purge-cert]
```

Solo crea `sites-available/booking-api-test.local.conf` (y su enlace) y un certificado autofirmado propio; no toca ningún otro virtualhost ni activa módulos, ejecuta
`apache2ctl configtest` antes de recargar (si falla, deshace y no recarga) y la recarga es graceful. Responde solo al nombre `booking-api-test.local` (ServerName/SNI): los demás
dominios del servidor no cambian. Con el certificado autofirmado el navegador avisará hasta que lo importes como de confianza; con una CA local, `--cert`/`--key`.

Falta el nombre: añade `booking-api-test.local` → IP del secundario en tu DNS local (o en `hosts` de cada equipo). Mientras no exista, `curl --resolve` lo prueba igual.

## Qué comprueba `verify`

- `scripts/smoke_test.sh`: `/health`, `/version` (la de `globals.py`), workers de emails y de recordatorios.
- Cabecera `X-Environment: staging`.
- Recuentos **antes y después** de migrar (`booking`, `local`, `worker`, `service`): las migraciones son aditivas, no deben cambiar nada.
- Las migraciones se aplican **dos veces** (idempotencia), en el orden de `docs/migrations/order.txt`; `tests/unit/test_staging.py` falla si una migración nueva no está en esa lista.
- Rellenado de clientes, purga y ETL del almacén **en seco** (`--dry-run`), contra los datos reales restaurados: cuántas filas tocarían.
- Sin `ERROR`/`Traceback` en los logs de los contenedores.

Después se puede ejecutar a mano lo que se quiera (`scripts/warehouse_etl.py --passes 5` para el backfill real del almacén de pruebas, `scripts/purge.py --yes`,
pruebas de la API con Postman o el frontend apuntado a la URL de pruebas...): es una copia, se borra al final.

## Límites

- **Estado de los datos:** el del último dump más los binlogs ya archivados (hasta ~6 h de retraso respecto al primario). No es una réplica en vivo.
- **Datos personales:** la BD de pruebas contiene los datos reales de clientes. Es una copia temporal en el mismo servidor que ya guarda el dump cifrado, que se
  borra con `down` (la clave `age` solo se usa para restaurar; no se deja texto claro en disco). No la dejes montada más de lo necesario.
- **Imágenes públicas:** se copian del `public/` del secundario; si ese directorio no está al día con el del primario, faltarán imágenes de la galería. No afecta a las pruebas de BD ni de emails.
- **Servidor web:** igual que el secundario (`flask run`), no Apache + SSL del primario: no ensaya certificados ni `mod_wsgi`.
- **Reinicio del frontend de respaldo:** mientras dura el ensayo el secundario no hace de respaldo (el frontend verá la URL caída). No lo uses durante una incidencia en el primario.
- **Tiempos:** una BD en el secundario puede ir más lenta que la del primario; los tiempos de las migraciones son una cota alta, no una medida exacta.
