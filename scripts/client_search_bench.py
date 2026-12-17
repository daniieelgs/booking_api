"""Mide el buscador de clientes (#267) y enseña el plan de ejecución de su consulta principal. SOLO LECTURA (SELECT y EXPLAIN).

Ejecutar desde la raíz del repo, en el mismo entorno que la API y, mejor, sobre la réplica de staging (`docs/staging.md`), que es una MariaDB real con los datos de producción:

    python scripts/client_search_bench.py --local <id> --queries garcia,"mar lop",maria@,600123 --runs 30
    python scripts/client_search_bench.py --local <id> --worker 4 --queries garcia      # como si buscara ese peluquero

Imprime por consulta los resultados, la mediana y el p95 en milisegundos, y el `EXPLAIN` de la consulta que agrupa por cliente. Presupuesto del issue: p95 < 100 ms con 18 meses de datos.
No escribe nada ni envía nada; el texto buscado solo sale por la consola, nunca por los logs.
"""
import argparse
import os
import statistics
import sys
import time

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

BUDGET_MS = 100


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Mide el buscador de clientes y muestra su EXPLAIN (solo lectura).')
    parser.add_argument('--local', required=True, help='id del local')
    parser.add_argument('--worker', type=int, default=None, help='buscar como este peluquero (por defecto, como la dueña)')
    parser.add_argument('--queries', required=True, help='textos a buscar, separados por comas')
    parser.add_argument('--runs', type=int, default=30, help='repeticiones por consulta (30)')
    return parser.parse_args(argv)


def percentile95(times):
    ordered = sorted(times)
    return ordered[max(0, int(len(ordered) * 0.95 + 0.9999) - 1)]


def explain(db, statement, parameters):
    """`EXPLAIN` de la sentencia tal como se ejecutó (parámetros incluidos), con la sintaxis de cada motor."""
    prefix = 'EXPLAIN QUERY PLAN ' if db.engine.dialect.name == 'sqlite' else 'EXPLAIN '
    raw = db.engine.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute(prefix + statement, parameters)
        return [' | '.join(str(c) for c in row) for row in cursor.fetchall()]
    finally:
        raw.close()


def run(args):
    from sqlalchemy import event
    from db import db
    from helpers import ClientSearch
    captured = []

    @event.listens_for(db.engine, 'before_cursor_execute')
    def capture(conn, cursor, statement, parameters, context, executemany):
        if 'GROUP BY booking.client_id' in statement and not captured:
            captured.append((statement, parameters))

    lines, ok = [], True
    for text in [q.strip() for q in args.queries.split(',') if q.strip()]:
        captured.clear()
        times, results = [], 0
        for _ in range(args.runs):
            started = time.perf_counter()
            page = ClientSearch.search(args.local, args.worker, text, ClientSearch.DEFAULT_LIMIT)
            times.append((time.perf_counter() - started) * 1000)
            results = len(page.clients)
        p95 = percentile95(times)
        ok &= p95 < BUDGET_MS
        lines.append('"%s" (%s): %d resultados · mediana %.1f ms · p95 %.1f ms · máx %.1f ms %s' % (
            text, page.field, results, statistics.median(times), p95, max(times), '' if p95 < BUDGET_MS else '  <-- SUPERA EL PRESUPUESTO'))
        if captured:
            lines += ['    ' + row for row in explain(db, *captured[0])]
    lines.append('Presupuesto p95 < %d ms: %s' % (BUDGET_MS, 'CUMPLIDO' if ok else 'NO CUMPLIDO'))
    return '\n'.join(lines)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    app = create_app()
    with app.app_context():
        print(run(args))
    return 0


if __name__ == '__main__':
    sys.exit(main())
