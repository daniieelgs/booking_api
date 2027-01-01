"""Corrige en el almacén los hechos que copiaron el precio nuevo del catálogo en vez del precio con el que se reservó (#340). Es el arreglo de
una vez para las reservas que el ETL procesó entre un cambio de precio y el despliegue de `service_booking.price`. Ejecutar desde la raíz del repo, en el
mismo entorno que la API, **después** de `prices-M2-backfill.sql` y de desplegar el código nuevo.

    python scripts/fix_frozen_prices.py --since "2027-01-01 15:44:00" --dry-run   # no escribe nada: muestra qué corregiría
    python scripts/fix_frozen_prices.py --since "2027-01-01 15:44:00"             # corrige y reconstruye los resúmenes afectados

`--since` es el instante **en UTC** del primer cambio de precio. Solo se toca un hecho si cumple las tres condiciones: se copió desde ese instante,
tiene el precio vigente del catálogo y la línea de la reserva guarda otro. Así no se reescriben los importes históricos de cambios anteriores.
Repetirlo no cambia nada. Código de salida: 0 bien, 2 mal uso (sin `WAREHOUSE_DATABASE_URI`).
"""
import argparse
import datetime
import os
import sys

sys.path.insert(0, os.getcwd())  # las rutas del proyecto se construyen desde la raíz del repo

CHUNK = 400


def _chunks(values):
    for i in range(0, len(values), CHUNK):
        yield values[i:i + CHUNK]


def fix_frozen_prices(engine, since: datetime.datetime, dry_run: bool = False) -> list:
    """Devuelve las líneas corregidas (o por corregir): `booking_id`, `service_id`, `day`, `before` y `after`. Necesita el contexto de la app."""
    from sqlalchemy import and_, func, select, update

    from db import db
    from helpers.WarehouseEtl import rebuild_clients, rebuild_days
    from helpers.WarehouseSchema import fact_booking, fact_booking_service
    from models.service import ServiceModel
    from models.service_booking import ServiceBookingModel

    with engine.connect() as conn:
        facts = {row.booking_id: row for row in conn.execute(
            select(fact_booking.c.local_id, fact_booking.c.booking_id, fact_booking.c.day, fact_booking.c.client_ref)
            .where(fact_booking.c.datetime_synced >= since))}
        copied = []
        for chunk in _chunks(list(facts)):
            copied += conn.execute(select(fact_booking_service.c.booking_id, fact_booking_service.c.service_id, fact_booking_service.c.price)
                                   .where(fact_booking_service.c.booking_id.in_(chunk))).all()

    booked = {}  # (booking_id, service_id) -> (precio de la línea, precio vigente)
    for chunk in _chunks(list(facts)):
        for booking_id, service_id, price, current in (db.session.query(ServiceBookingModel.booking_id, ServiceBookingModel.service_id,
                                                                        ServiceBookingModel.price, ServiceModel.price)
                                                       .join(ServiceModel, ServiceModel.id == ServiceBookingModel.service_id)
                                                       .filter(ServiceBookingModel.booking_id.in_(chunk)).all()):
            booked[(booking_id, service_id)] = (price, current)
    db.session.rollback()  # solo se lee: no deja transacción abierta

    wrong = []
    for row in copied:
        price, current = booked.get((row.booking_id, row.service_id), (None, None))
        if price is None or round(float(row.price), 2) != round(current, 2) or round(price, 2) == round(current, 2):
            continue
        wrong.append({'booking_id': row.booking_id, 'service_id': row.service_id, 'day': facts[row.booking_id].day,
                      'before': round(float(row.price), 2), 'after': round(price, 2)})

    if dry_run or not wrong:
        return wrong

    with engine.begin() as conn:
        for item in wrong:
            conn.execute(update(fact_booking_service).values(price=item['after']).where(and_(
                fact_booking_service.c.booking_id == item['booking_id'], fact_booking_service.c.service_id == item['service_id'])))
        days, clients = set(), set()
        for booking_id in {item['booking_id'] for item in wrong}:
            fact = facts[booking_id]
            total = conn.execute(select(func.sum(fact_booking_service.c.price)).where(fact_booking_service.c.booking_id == booking_id)).scalar()
            conn.execute(update(fact_booking).values(price=round(float(total), 2)).where(and_(
                fact_booking.c.local_id == fact.local_id, fact_booking.c.booking_id == booking_id)))
            days.add((fact.local_id, fact.day))
            if fact.client_ref:
                clients.add((fact.local_id, fact.client_ref))
        rebuild_days(conn, days)
        rebuild_clients(conn, clients, {(local_id, day.replace(day=1)) for local_id, day in days})
    return wrong


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Corrige precios copiados del catálogo en el almacén (#340).')
    parser.add_argument('--since', required=True, type=datetime.datetime.fromisoformat, help='instante UTC del primer cambio de precio')
    parser.add_argument('--dry-run', action='store_true', help='solo muestra; no escribe nada')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    from app import create_app  # import tardío: construir la app abre la configuración completa
    from helpers.WarehouseEtl import warehouse_engine

    app = create_app()
    with app.app_context():
        engine = warehouse_engine()
        if engine is None:
            print('WAREHOUSE_DATABASE_URI no está definido', file=sys.stderr)
            return 2
        lines = fix_frozen_prices(engine, args.since, dry_run=args.dry_run)
    for item in sorted(lines, key=lambda i: (i['day'], i['booking_id'], i['service_id'])):
        print(f"reserva {item['booking_id']}  servicio {item['service_id']}  {item['day']}  {item['before']} -> {item['after']}")
    verb = 'por corregir' if args.dry_run else 'corregidas'
    print(f"{len(lines)} líneas {verb}; {len({i['booking_id'] for i in lines})} reservas; "
          f"diferencia {sum(i['after'] - i['before'] for i in lines):.2f}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
