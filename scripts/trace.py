#!/usr/bin/env python3
"""Sigue un flujo (petición, tarea, reserva) por todos los logs estructurados y lo muestra como una línea de tiempo (#216).

    python scripts/trace.py <uuid>                 # todo lo que hizo ese flujo: petición, email, reintentos, errores
    python scripts/trace.py <id de reserva>        # toda la vida de una reserva (creación, emails, recordatorios...)
    python scripts/trace.py <clave> --dir private/logs --days 14 --errors-only
    python scripts/trace.py <clave> --json         # las líneas originales (JSON Lines) para seguir con jq u otro script

La clave es un `uuid` (el de la cabecera `X-Request-ID` de la respuesta o el de `booking.uuid_log`) o un número, que se toma como
`booking_id`. Además de las líneas de esa clave se incluyen las de los flujos relacionados: las tareas que encoló (mismo `uuid`)
y los recordatorios de la reserva (`origin_uuid` = el `uuid` de la reserva).

Solo usa la librería estándar: puede ejecutarse en el servidor sin el entorno de la API. Lee `<dir>/<servicio>-AAAA-MM-DD.jsonl`
(app, celery, reminders; `error-*` se ignora porque repite lo que ya está en los demás). Fechas en UTC salvo `--local-time`.
Código de salida: 0 si encontró algo, 1 si no, 2 si hay un error de uso.
"""
import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

FILE_RE = re.compile(r'^(?P<name>[a-z]+)-(?P<day>\d{4}-\d{2}-\d{2})\.jsonl$')
LEVEL_ORDER = {'DEBUG': 10, 'INFO': 20, 'WARNING': 30, 'ERROR': 40, 'CRITICAL': 50}
EXTRA_KEYS = ('booking_id', 'local_id', 'client_id', 'task_id', 'retries', 'method', 'route', 'status', 'duration_ms', 'origin_uuid')


def find_files(directory, days, today=None):
    """Ficheros diarios de los últimos `days` días (incluido hoy), sin `error-*`, ordenados por día."""
    today = today or datetime.now(timezone.utc).date()
    first = today - timedelta(days=days - 1)
    out = []
    for path in glob.glob(os.path.join(directory, '*.jsonl')):
        m = FILE_RE.match(os.path.basename(path))
        if not m or m.group('name') == 'error':
            continue
        day = datetime.strptime(m.group('day'), '%Y-%m-%d').date()
        if first <= day <= today:
            out.append((m.group('day'), path))
    return [p for _, p in sorted(out)]


def read_entries(paths):
    """Todas las líneas JSON válidas de los ficheros (y cuántas estaban corruptas)."""
    entries, bad = [], 0
    for path in paths:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(entry, dict) and 'ts' in entry:
                    entries.append(entry)
    return entries, bad


def select(entries, key):
    """Líneas del flujo `key` y de los relacionados. `key` numérico = `booking_id`; si no, un `uuid`."""
    by_booking = key.isdigit() and len(key) < 12
    uuids = set()
    for e in entries:
        if (by_booking and str(e.get('booking_id')) == key) or (not by_booking and key in (e.get('uuid'), e.get('origin_uuid'))):
            uuids.update(u for u in (e.get('uuid'), e.get('origin_uuid')) if u)
    if not by_booking:
        uuids.add(key)
    picked = [e for e in entries
              if e.get('uuid') in uuids or e.get('origin_uuid') in uuids or (by_booking and str(e.get('booking_id')) == key)]
    return sorted(picked, key=lambda e: e['ts'])


def _format_ts(ts, local):
    if not local:
        return ts[11:23]
    moment = datetime.strptime(ts, '%Y-%m-%dT%H:%M:%S.%fZ').replace(tzinfo=timezone.utc).astimezone()
    return moment.strftime('%H:%M:%S.') + f'{moment.microsecond // 1000:03d}'


def render(entries, local=False, errors_only=False, min_level='DEBUG'):
    lines, day, short = [], None, {}
    minimum = LEVEL_ORDER.get(min_level, 10)
    if errors_only:
        minimum = LEVEL_ORDER['WARNING']
    shown = [e for e in entries if LEVEL_ORDER.get(e.get('level'), 20) >= minimum]
    for e in shown:
        if e['ts'][:10] != day:
            day = e['ts'][:10]
            lines.append(f'--- {day} (UTC) ---' if not local else f'--- {day} ---')
        uuid = e.get('uuid', '-')
        flow = short.setdefault(uuid, chr(ord('a') + len(short) % 26))
        extras = ' '.join(f'{k}={e[k]}' for k in EXTRA_KEYS if k in e and k != 'origin_uuid')
        if e.get('data'):
            extras += ' ' + json.dumps(e['data'], ensure_ascii=False, separators=(',', ':'))
        lines.append(f'{_format_ts(e["ts"], local)} {e.get("level", "?"):<7} [{flow}] {e.get("service", "?"):<15} '
                     f'{e.get("event", "?")}  {e.get("msg", "")}' + (f'  | {extras.strip()}' if extras.strip() else ''))
        error = e.get('error')
        if error:
            stack = (error.get('stack') or f'{error.get("type")}: {error.get("message")}').rstrip()
            lines.extend('        ' + s for s in stack.splitlines())
    return lines, short


def summary(entries, short):
    if not entries:
        return []
    first, last = entries[0], entries[-1]
    span = (datetime.strptime(last['ts'], '%Y-%m-%dT%H:%M:%S.%fZ') - datetime.strptime(first['ts'], '%Y-%m-%dT%H:%M:%S.%fZ')).total_seconds()
    warnings = sum(1 for e in entries if e.get('level') == 'WARNING')
    errors = sum(1 for e in entries if LEVEL_ORDER.get(e.get('level'), 0) >= 40)
    out = ['', f'{len(entries)} líneas, {len(short)} flujo(s): ' + ', '.join(f'[{letter}] {uuid[:8]}' for uuid, letter in short.items()),
           f'de {first["ts"]} a {last["ts"]} ({span:.1f} s); {warnings} aviso(s), {errors} error(es); último evento: {last.get("event")}']
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description='Sigue un flujo por los logs estructurados.')
    parser.add_argument('key', help='uuid del flujo (X-Request-ID, booking.uuid_log) o id de reserva (número)')
    parser.add_argument('--dir', default=os.getenv('LOG_DIR', 'private/logs'), help='carpeta de logs (por defecto LOG_DIR o private/logs)')
    parser.add_argument('--days', type=int, default=7, help='cuántos días hacia atrás buscar (por defecto 7)')
    parser.add_argument('--json', action='store_true', help='escribe las líneas originales (JSON Lines)')
    parser.add_argument('--errors-only', action='store_true', help='solo WARNING o superior')
    parser.add_argument('--level', default='DEBUG', choices=sorted(LEVEL_ORDER), help='nivel mínimo a mostrar')
    parser.add_argument('--local-time', action='store_true', help='hora local en lugar de UTC')
    args = parser.parse_args(argv)

    if args.days < 1 or not os.path.isdir(args.dir):
        print(f'La carpeta de logs no existe o --days no es válido: {args.dir}', file=sys.stderr)
        return 2
    paths = find_files(args.dir, args.days)
    entries, bad = read_entries(paths)
    picked = select(entries, args.key)
    if not picked:
        print(f'Nada para "{args.key}" en {len(paths)} fichero(s) de los últimos {args.days} día(s) de {args.dir}.', file=sys.stderr)
        return 1
    if args.json:
        for e in picked:
            print(json.dumps(e, ensure_ascii=False, separators=(',', ':')))
        return 0
    lines, short = render(picked, local=args.local_time, errors_only=args.errors_only, min_level=args.level)
    print('\n'.join(lines + summary(picked, short)))
    if bad:
        print(f'({bad} línea(s) ilegible(s) ignoradas)', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
