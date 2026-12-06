# Clave del cliente (`client_key`)

Identificador seudónimo de un cliente para el almacén de datos y la baja por inactividad (#219, dentro del programa de datos #212). El código está en `helpers/ClientKey.py` y la administración en `scripts/client_key.py`.

## Qué es y qué no es

`client_key = HMAC-SHA256(clave_del_local, teléfono_normalizado)` en hexadecimal (64 caracteres). La clave de cada local se deriva con HKDF-SHA256 de una **clave maestra**: el mismo teléfono da claves distintas en locales distintos, así que los locales no se pueden cruzar.

- **No se guarda en la BD operativa.** Mientras un cliente existe, su teléfono sigue en `client.phone_norm`; la clave se **calcula al vuelo** cuando hace falta fuera de esa tabla: el ETL del almacén (#222) y la baja a 24 meses sin visitas (#226). Por eso `client` y los recordatorios no cambian.
- **Es un seudónimo, no un anónimo.** Un teléfono tiene pocas combinaciones posibles: quien tenga la clave maestra **y** las claves del almacén puede recuperar los teléfonos por fuerza bruta con un equipo normal en poco tiempo. La protección es que nunca estén las dos cosas juntas (ver «Dónde vive la clave»). El almacén sin la clave maestra no revela teléfonos.
- **Sin la clave maestra no hay correlación.** Si se perdiera, el almacén seguiría teniendo sus hechos, pero no se podría saber a qué cliente pertenece cada clave ni darla de baja (#226). Por eso hay copia.

## Dónde vive la clave

| Pieza | Dónde | Qué protege |
|---|---|---|
| Clave maestra (32 B aleatorios) | Tabla `client_key_secret`, **cifrada** con AES-256-GCM (`wrapped_key`, ligada a su `version`) | La BD compartida por los dos servidores es la única fuente: no puede haber dos claves distintas |
| `CLIENT_KEY_KEK` (clave que abre la anterior) | `.env` raíz del **primario** (donde corren el ETL y las bajas). No en la BD, no en git, no en los backups | La BD sola, sus backups y el secundario no bastan para recuperar nada |
| Copia de la `CLIENT_KEY_KEK` | Fuera del servidor (gestor de contraseñas del dueño) | Si se pierde, la clave maestra no se puede abrir |

**Alcance de la protección (modelo de amenaza).** La clave protege el **almacén** y los exports: sin la clave maestra, un `client_key` no se puede vincular a un teléfono. **No protege la BD operativa**: `client.phone_norm` está en claro en esa BD y en sus backups. Y la KEK está en el primario, que también tiene la BD: quien comprometa ese servidor lo tiene todo. Es una barrera entre el almacén y los datos personales, no una defensa del primario.

La clave maestra en claro solo existe en la memoria del proceso que la carga (`ClientKeyring`); nunca se escribe en logs, mensajes de error ni salida de los scripts (hay tests que lo vigilan). Los backups de la BD contienen `wrapped_key` cifrada: sin la `CLIENT_KEY_KEK` no sirve.

**El secundario no tiene la `CLIENT_KEY_KEK`.** Comparte la BD, pero no calcula claves. Si el primario cae, el ETL y las bajas se pausan (nada se pierde).

## Puesta en marcha (una vez)

Orden, en horas de baja carga y con aprobación del dueño: el DDL antes del código.

1. Backup reciente (`docs/db-backups.md`) y aplicar `docs/migrations/clientkey-M1-client-key-secret.sql` (aditivo: una tabla sin datos de clientes). Comprobar con `SHOW CREATE TABLE client_key_secret`.
2. Generar la KEK: `python scripts/client_key.py generate-kek`. Se muestra **una vez**: ponla en `CLIENT_KEY_KEK` del `.env` raíz del primario y guarda una copia fuera del servidor.
3. Desplegar el código y reiniciar. Mientras nada llame a `load_keyring()` (aún nada lo hace hasta #222), la KEK no se usa.
4. Crear la clave maestra: `python scripts/client_key.py init` (dentro del contenedor del primario, desde la raíz del repo).
5. Verificar: `python scripts/client_key.py status` debe decir `versión 1 (vigente) ... se abre`. Comprobar también que el `.env` raíz del secundario **no** tiene `CLIENT_KEY_KEK`: el código es el mismo y la leería.
6. Comprobar que la copia de la KEK fuera del servidor abre la clave (es la única forma de recuperarla) y repetirlo de vez en cuando. Una vez borrados los teléfonos (#226) no se puede recalcular nada: la copia es imprescindible.

Nada de esto cambia el comportamiento de la API ni de los recordatorios.

## Operaciones

| Quiero | Orden | Notas |
|---|---|---|
| Ver las versiones y si se abren | `status` | Sale con código 1 si alguna no se abre con la KEK actual. Nunca muestra claves |
| Rotar la clave maestra | `rotate` | Crea la versión siguiente. Después hay que **recalcular lo que dependa de la anterior** (las claves del almacén, #222) y solo entonces `retire` |
| Retirar versiones antiguas | `retire --below N --yes` | Borra las anteriores a N. Hazlo cuando nada dependa ya de ellas |
| Cambiar la `CLIENT_KEY_KEK` | `rewrap` | Pon la antigua en `CLIENT_KEY_KEK_OLD` (por entorno, no por argumento; escribirla en línea queda en el historial de la shell: usa `read -s` o un fichero temporal), la nueva en `CLIENT_KEY_KEK` y ejecútalo: re-cifra todas las versiones, todo o nada. Las claves maestras no cambian y todos los `client_key` siguen valiendo |

**Rotar recalcula, no descifra.** Como mientras un cliente existe su teléfono está en `client.phone_norm`, las claves nuevas se calculan desde ahí; la versión antigua solo hace falta para localizar en el almacén las filas con la clave antigua (`load_keyring(version)`).

## Si algo sale mal

| Situación | Qué pasa | Qué hacer |
|---|---|---|
| **Se pierde la KEK** (y no hay copia) | La clave maestra no se abre: no hay correlación nueva con el almacén | Con aprobación del dueño, vaciar `client_key_secret` a mano (`DELETE FROM client_key_secret`; `init` se niega si ya hay versiones), `generate-kek` + `init`, y aceptar que el histórico del almacén queda sin vincular. Por eso la copia fuera del servidor |
| **Se filtra la KEK** (sin la BD) | Sin la BD no sirve de nada, pero cualquier copia antigua de la BD (los backups duran 35 días) se sigue abriendo con ella | `generate-kek` y `rewrap`, **y además `rotate`** + recalcular + `retire`: `rewrap` cambia la KEK, no la clave maestra. Revisar cómo se filtró |
| **Se filtran la KEK y la BD (o un backup)** | Quien tenga además las claves del almacén puede recuperar teléfonos por fuerza bruta | `rotate` + recalcular el almacén + `retire` las versiones antiguas, y `rewrap` con KEK nueva. Tratarlo como una brecha de datos personales (evaluar la notificación a la AEPD, 72 h) |
| **Se restaura un backup antiguo** | Puede traer menos versiones | `status`: si falta la vigente, hay que recalcular desde `client.phone_norm` con la que quede. Aplica también el procedimiento de `docs/db-backups.md` para reaplicar supresiones |
| **Una versión no se abre** (`status` la marca) | Alguien cambió la KEK sin `rewrap`, o la fila se alteró | Restaurar la KEK anterior y hacer `rewrap`; la etiqueta GCM impide que una fila alterada pase por válida |

## Detalles que importan a quien la use

- **`local_id` es siempre el `str` del id del local** (`local.id`, 32 caracteres). Otra forma de escribirlo daría otra clave sin avisar; el ETL (#222) debe usar siempre la misma.
- **La clave no lleva su versión.** Quien guarde un `client_key` (el almacén) debe guardar también con qué versión de la clave maestra se calculó (`ring.version`), o no sabrá qué recalcular al rotar.
- **`init` y `rotate` crean exactamente la versión que vieron:** si otro proceso se adelanta, no crean ninguna más. No lances `rotate`, `init` ni `retire` mientras corre `rewrap`.
- **`retire` no borra nada si la versión que se queda no se abre** con la KEK actual.

## Cómo lo usarán otras tareas

```python
from helpers.ClientKey import load_keyring
ring = load_keyring()                       # una vez por lote, no por cliente
key = ring.client_key(local_id, phone_norm)  # phone_norm: E.164 sin '+', ya normalizado (helpers/PhoneHelper.py)
```

`client_key` rechaza (`ValueError`) lo que no sea un teléfono normalizado y un local, para no calcular nunca la clave de un dato que no es un teléfono. El ETL (#222) y la baja a 24 meses (#226) la usan; ninguna tabla de la BD operativa guarda el resultado. La tabla `client_key_secret` no contiene datos de clientes, así que no figura en `helpers/ClientDataMap.py`.

## Eventos de log

`client_key.created`, `client_key.retired` y `client_key.rewrapped` llevan versiones, nunca claves (`docs/logging.md`).
