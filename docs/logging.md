# Logs: qué se registra y qué nunca

Código: `globals.py` (`log()`), `helpers/LogSanitizer.py` y `helpers/LoggingMiddleware.py` (`@log_route`). Tests: `tests/unit/test_log_sanitizer.py`. Origen: #213, dentro del programa de datos (#212); el rediseño completo (JSON, ficheros por tipo, `uuid` de extremo a extremo, retención de 90 días) es #216.

## Reglas (obligatorias para cualquier `log(...)` nuevo)

- **Nunca** credenciales: ni `Authorization`, ni cookies, ni JWT, ni contraseñas, ni el usuario SMTP. Solo se anota si la petición trae credencial (`"auth": "present"|"none"`).
- **Nunca** datos personales en claro (nombre, email, teléfono, comentario). Para identificar una reserva o un cliente usa `booking_id`, `client_id` o `local_id`. Si hay que mostrar un email, `helpers.LogSanitizer.mask_email(x)` (`j***@example.com`); un teléfono, `mask_phone(x)` (`+** *** ** ** 03`).
- El cuerpo de una petición no se vuelca: se registran los **nombres** de los campos (`json_fields`, `form_fields`, `files`) y el tamaño. Los parámetros de la URL (`args`) se registran saneados.
- El cuerpo de una respuesta solo se registra si es un error (>= 400), saneado. Las respuestas correctas solo dejan tipo y tamaño.
- Solo se registran las cabeceras de una lista blanca (`SAFE_HEADERS`: `Content-Type`, `Content-Length`, `Host`, `Origin`, `User-Agent`, `Accept`).

## Red de seguridad

`log()` pasa **todo** mensaje y todo error por `redact_text()`, aunque el código llamante se haya olvidado: enmascara emails, teléfonos, JWT, `Bearer ...` y valores de `password=`, `token=`, `secret=`, `api_key=`. Esto cubre también los mensajes de excepción (los de SQLAlchemy incluyen los parámetros de la sentencia, con emails y teléfonos). `@log_route` redacta además la traza que imprime por `stderr` ante un error 500. No sustituye a evitar el dato en origen: un nombre propio en texto libre no se puede detectar.

## Cómo investigar sin datos personales

Busca por `uuid_log` de la reserva, por `booking_id` o por la hora, no por email ni teléfono. Para saber qué reserva es de un cliente, consulta la BD.

## Los logs anteriores a #213

Los ficheros ya escritos pueden contener tokens y datos de clientes en claro: se tratan fuera del repo (issue #119, la hace el dueño en los servidores) y caducan con la purga (#215).
