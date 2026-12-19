"""Informe de la telemetría técnica (#225): qué local carga más, a qué horas hay más actividad, qué endpoints se usan y tardan más, si hoy se responde
más lento que hace una semana y cuándo conviene hacer mantenimiento. SOLO LECTURA (lee las tablas `tel_*` del almacén).

Ejecutar desde la raíz del repo y en el mismo entorno que la API (usa `WAREHOUSE_DATABASE_URI`):

    python scripts/telemetry_report.py                       # últimos 30 días, todos los servidores y locales
    python scripts/telemetry_report.py --days 7 --server <SERVER_NAME>
    python scripts/telemetry_report.py --local <id> --json   # para otras herramientas

Cómo leerlo y cómo decidir la ventana de despliegue: `docs/telemetry.md`. No es un endpoint ni sale por `/stats`: es para quien administra el sistema.
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

from helpers import TelemetryReport as tr  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Informe de telemetría técnica (solo lectura).')
    parser.add_argument('--days', type=int, default=30, help='días de histórico (30)')
    parser.add_argument('--server', default=None, help='limita a un servidor (su SERVER_NAME)')
    parser.add_argument('--local', default=None, help='limita a un local (su id)')
    parser.add_argument('--tz', default=None, help='zona horaria para horas y ventanas (por defecto TELEMETRY_TIMEZONE)')
    parser.add_argument('--json', action='store_true', help='salida en JSON')
    return parser.parse_args(argv)


def _ms(value, open_ended=False):
    return '—' if value is None else f'{">" if open_ended else ""}{value:g} ms'


def _pct(value):
    return '—' if value is None else f'{value:+.1f}%'


def format_report(data: dict) -> str:
    p = data['period']
    lines = [f'Telemetría técnica · {p["days"]} días hasta {p["until"][:16]} UTC · horas en {p["timezone"]}'
             + (f' · servidor {p["server"]}' if p['server'] else '') + (f' · local {p["local"]}' if p['local'] else ''), '']
    lines.append('1. Carga por local (quién consume más: tiempo de servidor y de BD)')
    if not data['load_by_local']:
        lines.append('   Sin datos.')
    for r in data['load_by_local'][:10]:
        lines.append('   %-34s %8d peticiones (%4.1f%%)  servidor %5.1f%%  BD %5.1f%%  p95 %s  5xx %d' % (
            r['local_id'], r['requests'], r['share_requests'], r['share_duration_ms_total'], r['share_db_ms_total'], _ms(r['p95_ms'], r['p95_open']), r['errors_5xx']))
    a = data['activity']
    lines += ['', '2. Actividad (media de peticiones por hora, en hora local)']
    if a['peak']:
        lines.append('   Hora punta:  %s a las %02d:00 (%g peticiones/hora de media)' % (a['peak']['weekday'], a['peak']['hour'], a['peak']['avg_requests']))
        lines.append('   Hora valle:  %s a las %02d:00 (%g)' % (a['valley']['weekday'], a['valley']['hour'], a['valley']['avg_requests']))
        lines.append('   Por hora del día: ' + ' '.join('%02d:%g' % (h, v) for h, v in enumerate(a['hour_of_day']) if v))
    else:
        lines.append('   Sin datos.')
    lines += ['', '3. Endpoints más usados']
    for e in data['busiest_endpoints']:
        lines.append('   %-6s %-52s %8d  p50 %s  p95 %s  5xx %d' % (e['method'], e['route'][:52], e['requests'], _ms(e['p50_ms']), _ms(e['p95_ms'], e['p95_open']), e['errors_5xx']))
    lines += ['', '4. Endpoints más lentos (p95, con al menos %d peticiones)' % tr.MIN_REQUESTS_FOR_RANKING]
    for e in data['slowest_endpoints']:
        lines.append('   %-6s %-52s p95 %s  p99 %s  %d peticiones  BD %.0f%% del tiempo' % (
            e['method'], e['route'][:52], _ms(e['p95_ms'], e['p95_open']), _ms(e['p99_ms'], e['p99_open']), e['requests'],
            100 * e['db_ms_total'] / e['duration_ms_total'] if e['duration_ms_total'] else 0))
    w = data['week_over_week']
    lines += ['', '5. Esta semana contra la anterior (últimos 7 días frente a los 7 previos)',
              '   Peticiones: %d frente a %d · p50 %s (%s) · p95 %s (%s) · media %s (%s)' % (
                  w['current']['requests'], w['previous']['requests'], _ms(w['current']['p50_ms']), _pct(w['p50_change_pct']),
                  _ms(w['current']['p95_ms'], w['current']['p95_open']), _pct(w['p95_change_pct']), _ms(w['current']['avg_ms']), _pct(w['avg_change_pct']))]
    for c in w['routes']:
        lines.append('   %-6s %-52s p95 %g → %g ms (%s)' % (c['method'], c['route'][:52], c['p95_before_ms'], c['p95_now_ms'], _pct(c['p95_change_pct'])))
    m = data['maintenance']
    lines += ['', '6. Ventana de mantenimiento (menos peticiones por ocurrencia%s)' % (', colas vacías y /health ok' if m['queue_data'] else '; sin muestras de colas todavía')]
    if not m['windows']:
        lines.append('   Sin datos.')
    for c in m['windows']:
        lines.append('   %s a las %02d:00 · %g peticiones/hora de media (%d observaciones)%s%s' % (
            c['weekday'], c['hour'], c['avg_requests'], c['occurrences'],
            f' · cola máx {c["queue_max"]}' if c['queue_max'] else '', ' · /health no ok en alguna muestra' if c['unhealthy_samples'] else ''))
    lines.append('   (Ciñe la ventana al horario de cierre del salón: este cálculo no lo conoce.)')
    return '\n'.join(lines)


def run(args, engine=None, now=None):
    """Texto a mostrar (con un motor de almacén ya abierto, o abriendo el configurado)."""
    import globals as g
    if engine is None:
        from helpers.WarehouseEtl import warehouse_engine
        engine = warehouse_engine()
        if engine is None:
            raise SystemExit('Falta WAREHOUSE_DATABASE_URI: no hay almacén al que leer.')
    data = tr.report(engine, now or datetime.datetime.utcnow(), days=args.days, tz_name=args.tz or g.TELEMETRY_TIMEZONE, server=args.server, local=args.local)
    return json.dumps(data, indent=2, ensure_ascii=False) if args.json else format_report(data)


def main(argv=None):
    args = parse_args(argv)
    print(run(args))
    return 0


if __name__ == '__main__':
    sys.exit(main())
