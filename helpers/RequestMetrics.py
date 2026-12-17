"""Tiempo y número de consultas a la base de datos de cada petición (#225, docs/telemetry.md).

Dos escuchas globales de SQLAlchemy (`before_cursor_execute` y `after_cursor_execute`) suman en `flask.g` el tiempo que la petición pasa dentro de
la BD y cuántas consultas lanza; `helpers/RequestLogging.py` los vuelca en la línea `http.request` (`data.db_ms`, `data.db_queries`), de donde los
lee la agregación horaria. Coste por consulta: dos lecturas de reloj y dos sumas (microsegundos); no escriben nada ni hacen E/S.

- Solo cuentan **dentro de una petición** (hay contexto de aplicación y `g.log_start`): las tareas de Celery, los scripts y los tests no acumulan nada.
- Cuentan todas las conexiones (la operacional y la del almacén de `/stats`): es «tiempo de BD de la petición», sin distinguir cuál.
- El texto de la consulta y sus parámetros **nunca** se guardan: solo la duración y el contador.
"""
import time

from flask import g, has_app_context
from sqlalchemy import event
from sqlalchemy.engine import Engine

_installed = False



def _before(conn, cursor, statement, parameters, context, executemany):
    context._telemetry_start = time.perf_counter()


def _after(conn, cursor, statement, parameters, context, executemany):
    started = getattr(context, '_telemetry_start', None)
    if started is None:  # la escucha se instaló a mitad de esta ejecución
        return
    elapsed = (time.perf_counter() - started) * 1000
    try:
        state = g.telemetry_db  # una sola lectura del proxy: solo existe dentro de una petición (lo crea `reset()`)
    except (AttributeError, RuntimeError):  # fuera de una petición (Celery, scripts, tests) no se acumula nada
        return
    state[0] += elapsed
    state[1] += 1


def install() -> None:
    """Conecta las escuchas (una sola vez por proceso, aunque se construyan varias apps)."""
    global _installed
    if _installed:
        return
    event.listen(Engine, 'before_cursor_execute', _before)
    event.listen(Engine, 'after_cursor_execute', _after)
    _installed = True


def uninstall() -> None:
    """Solo para tests."""
    global _installed
    if _installed:
        event.remove(Engine, 'before_cursor_execute', _before)
        event.remove(Engine, 'after_cursor_execute', _after)
        _installed = False


def reset() -> None:
    """Pone a cero los contadores al empezar una petición."""
    if has_app_context():
        g.telemetry_db = [0.0, 0]  # [milisegundos en la BD, consultas]


def snapshot() -> dict:
    """`{'db_ms': ..., 'db_queries': ...}` de la petición en curso (vacío si no ejecutó ninguna consulta)."""
    state = g.get('telemetry_db') if has_app_context() else None
    if not state or not state[1]:
        return {}
    return {'db_ms': round(state[0], 1), 'db_queries': state[1]}
