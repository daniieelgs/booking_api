"""Logs de Celery (#216): el `uuid` de la petición viaja a la tarea y cada tarea deja su ciclo de vida en el log.

Sin tocar ninguna llamada a `.delay(...)`:
- `before_task_publish` copia el `uuid` del flujo actual (petición HTTP o tarea) a la cabecera `log_uuid` del mensaje.
- `task_prerun` lo recupera y lo fija en el contexto de log (si no viene, p. ej. tareas del beat, genera uno nuevo): todo lo que la
  tarea registre lleva ese `uuid`, el mismo que `booking.uuid_log`, así que una reserva se sigue de la petición al email.
- `task_postrun`/`task_failure`/`task_retry` escriben `task.finished`, `task.failed` (con el traceback completo) y `task.retry`.
No se registran los argumentos de la tarea: pueden llevar datos personales.
"""
import time

from celery.signals import before_task_publish, task_failure, task_postrun, task_prerun, task_retry

from globals import log
from helpers import StructuredLog
from helpers.security import generateUUID

UUID_HEADER = 'log_uuid'
_running = {}  # task_id -> (inicio, token de contexto)


@before_task_publish.connect
def _propagate_uuid(headers=None, **_):
    uuid = StructuredLog.current_uuid()
    if headers is not None and uuid:
        headers[UUID_HEADER] = uuid


@task_prerun.connect
def _task_started(task_id=None, task=None, **_):
    request = getattr(task, 'request', None)
    uuid = (request.get(UUID_HEADER) if request is not None and hasattr(request, 'get') else None) or generateUUID()
    token = StructuredLog.bind(uuid=uuid, task_id=task_id, retries=getattr(request, 'retries', None) or None)
    _running[task_id] = (time.perf_counter(), token)
    log('Task started', level='DEBUG', event='task.started', task=getattr(task, 'name', None))


@task_postrun.connect
def _task_finished(task_id=None, task=None, state=None, **_):
    started, token = _running.pop(task_id, (None, None))
    log('Task finished', event='task.finished', task=getattr(task, 'name', None), state=state,
        duration_ms=round((time.perf_counter() - started) * 1000, 1) if started is not None else None)
    if token is not None:
        StructuredLog.reset(token)


@task_failure.connect
def _task_failed(task_id=None, exception=None, sender=None, **_):
    log('Task failed', level='ERROR', event='task.failed', error=exception, task=getattr(sender, 'name', None))


@task_retry.connect
def _task_retry(request=None, reason=None, **_):
    log('Task will be retried', level='WARNING', event='task.retry', error=reason, task=getattr(request, 'task', None),
        retries=getattr(request, 'retries', None))
