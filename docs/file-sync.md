# Sincronización de ficheros públicos entre servidores (#319)

Los logos, la galería y las páginas (plantillas de correo incluidas) se guardan en el disco de cada servidor (`public/<local>/`), pero la base de datos es compartida. Con esta funcionalidad **basta con hacer el `POST /api/v1/files/...` en un servidor**: el otro obtiene el fichero solo. No se guarda ningún contenido en la base de datos.

## Cómo funciona

La tabla `file` anota, por fichero, la huella del contenido vigente (`sha256`) y la URL del servidor que lo subió (`source_url`).

| Situación | Qué pasa |
|---|---|
| Fichero nuevo, pedido al otro servidor | Lo descarga de `source_url`, comprueba la huella, lo guarda y lo devuelve. La siguiente vez sale de su disco |
| La descarga falla o la huella no coincide | `500`; no lo reintenta durante 60 s |
| Fichero borrado (`DELETE` en cualquier servidor) | Deja de servirse al momento en los dos (manda la base de datos); el fichero sobrante se retira en la siguiente sincronización |
| Fichero modificado (una página subida de nuevo) | El otro servidor sigue con la versión anterior **hasta la siguiente sincronización** (diaria o manual) |
| Fichero editado a mano | La sincronización lo sustituye por el registrado y guarda la copia editada en la papelera. En el propio servidor de origen solo se avisa |

Las plantillas de los correos de reserva y de privacidad usan el mismo mecanismo, así que un servidor nunca envía un correo sin plantilla por no tenerla todavía.

La petición de descarga lleva la cabecera `X-File-Sync`, y quien la recibe nunca descarga a su vez: no hay bucles.

## Sincronización

- **Diaria:** la tarea `sync_public_files` del beat de cada servidor (05:00 por defecto), si `FILE_SYNC_ENABLED=1`.
- **Manual, por API** (actúa en el servidor al que llamas), con token de administrador:

```
POST /api/v1/admin/files/sync?dry_run=true
```

- **Manual, por consola**, dentro del contenedor `worker` para que los ficheros queden con el usuario correcto:

```
docker compose --env-file ./docker/.env -f ./docker/docker-compose.prod.yml exec worker python scripts/sync_files.py --dry-run
```

Sin `--dry-run` aplica los cambios. **Si cambias una plantilla, lanza una sincronización en el otro servidor** en lugar de esperar a la diaria.

Las sincronizaciones manuales no dependen de `FILE_SYNC_ENABLED`.

### Protecciones

- No retira nada si la consulta a la base de datos falla o la tabla `file` llega vacía.
- Solo actúa en `public/<local>/images/logos`, `images/gallery` y `pages`.
- No toca ficheros modificados hace menos de 10 minutos.
- Los registros sin huella no se descargan ni se borran.
- Si el origen está caído o la huella no coincide, conserva la copia local y reintenta en la siguiente ejecución.
- Lo retirado o sustituido va a `private/file-sync/trash/<fecha>/` y se borra a los 30 días.
- En el modo de pruebas (`STAGING_MODE`) está siempre apagada y no modifica ficheros.

`private/file-sync/manifest.json` solo evita recalcular las huellas cuando no han cambiado el tamaño ni la fecha; se puede borrar sin consecuencias.

## Configuración

| Variable | Por defecto | Qué hace |
|---|---|---|
| `FILE_SYNC_ENABLED` | `0` | Activa la tarea diaria y la descarga al vuelo |
| `FILE_SYNC_SELF_URL` | vacía | URL pública de **este** servidor (`https://...`). Se anota como origen de lo que se sube aquí; sin ella, el otro no puede descargarlo |
| `FILE_SYNC_HOUR`, `FILE_SYNC_MINUTE` | `5`, `0` | Hora local de la tarea diaria |
| `FILE_SYNC_FOLDER` | `private/file-sync` | Manifiesto y papelera |

Tras cambiarlas hay que reiniciar `web`, `worker` y `beat`.

## Puesta en marcha

1. Aplicar `docs/migrations/files-M1-sync.sql` en la base de datos (antes de desplegar el código en ningún servidor).
2. Desplegar el código en los dos servidores con la sincronización apagada.
3. En el servidor que tiene todos los ficheros (el primario): configurar `FILE_SYNC_SELF_URL`, reiniciar y registrar lo existente:

```
python scripts/sync_files.py --register --dry-run
python scripts/sync_files.py --register
```

4. En el otro: configurar su `FILE_SYNC_SELF_URL`, ejecutar `python scripts/sync_files.py --dry-run`, revisar lo que descargaría y retiraría, y activar `FILE_SYNC_ENABLED=1`.
5. Activar `FILE_SYNC_ENABLED=1` también en el primero.

Lo que se suba desde un servidor que todavía no tenga esta versión o su `FILE_SYNC_SELF_URL` queda sin huella u origen: ejecutar `--register` allí.

## Vigilancia

Eventos `file_sync.*` (`docs/logging.md`). `file_sync.run` con `failed > 0` sale como `WARNING`; los motivos son:

| Motivo | Significado |
|---|---|
| `unreachable`, `http_<código>`, `too_large` | El origen no entregó el fichero (límite: 25 MB) |
| `hash_mismatch` | El origen entregó un contenido distinto del registrado |
| `missing_at_origin`, `differs_from_database` | El propio servidor de origen ha perdido o cambiado el fichero: volver a subirlo |
| `missing_locally` | Al registrar, el fichero no está en este servidor |
| `write_error` | Permisos o disco (ver el traceback) |
