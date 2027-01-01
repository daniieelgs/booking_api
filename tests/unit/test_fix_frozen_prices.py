"""`scripts/fix_frozen_prices.py` (#340): corrige en el almacén solo los hechos copiados con el precio nuevo del catálogo."""
import datetime

from sqlalchemy import select

from app import db
from helpers.WarehouseSchema import fact_booking_service, sum_client_month, sum_day
from models.service import ServiceModel
from models.service_booking import ServiceBookingModel
from scripts.fix_frozen_prices import fix_frozen_prices
from tests.unit.test_warehouse_etl import A, DONE, EtlTestCase

LONG_AGO = datetime.datetime(2000, 1, 1)  # cualquier hecho copiado en el test es posterior


class TestFixFrozenPrices(EtlTestCase):

    def copied_with_the_new_price(self, **kw):
        """Reserva que el ETL antiguo copió con el precio nuevo (20) aunque se reservó a 15."""
        booking_id = self.book(**kw)
        self.line_price(booking_id, None)  # sin precio guardado, el ETL toma el del catálogo, como el código anterior
        db.session.query(ServiceModel).filter_by(id=self.service[A]).update({'price': 20.0})
        db.session.commit()
        self.etl()
        self.line_price(booking_id, 15.0)  # lo que hace prices-M2
        return booking_id

    def line_price(self, booking_id, price):
        db.session.query(ServiceBookingModel).filter_by(booking_id=booking_id, service_id=self.service[A]).update({'price': price})
        db.session.commit()

    def fix(self, since=LONG_AGO, dry_run=False):
        return fix_frozen_prices(self.dw, since, dry_run=dry_run)

    def line_facts(self, booking_id):
        return sorted(float(r[0]) for r in self.q(select(fact_booking_service.c.price).where(fact_booking_service.c.booking_id == booking_id)))

    def test_fixes_the_fact_its_lines_and_the_revenue_summaries(self):
        client = self.client()
        b = self.copied_with_the_new_price(status=DONE, client=client, services=[self.service[A], self.service2[A]], minutes=90)
        self.assertEqual(float(self.fact(b).price), 60.0)

        lines = self.fix()

        self.assertEqual([(i['booking_id'], i['before'], i['after']) for i in lines], [(b, 20.0, 15.0)])
        self.assertEqual(float(self.fact(b).price), 55.0)
        self.assertEqual(self.line_facts(b), [15.0, 40.0])
        self.assertEqual(float(self.q(select(sum_day.c.revenue))[0][0]), 55.0)
        self.assertEqual(float(self.q(select(sum_client_month.c.revenue))[0][0]), 55.0)

    def test_dry_run_reports_but_writes_nothing(self):
        b = self.copied_with_the_new_price()

        self.assertEqual(len(self.fix(dry_run=True)), 1)

        self.assertEqual(float(self.fact(b).price), 20.0)
        self.assertEqual(self.line_facts(b), [20.0])

    def test_running_it_twice_changes_nothing_the_second_time(self):
        self.copied_with_the_new_price()
        self.fix()
        self.assertEqual(self.fix(), [])

    def test_a_fact_copied_before_the_price_change_is_not_touched(self):
        b = self.copied_with_the_new_price()
        self.assertEqual(self.fix(since=datetime.datetime.utcnow() + datetime.timedelta(minutes=1)), [])
        self.assertEqual(float(self.fact(b).price), 20.0)

    def test_an_older_historic_price_is_not_rewritten(self):
        b = self.book(status=DONE)
        self.etl()  # copiado a 15
        db.session.query(ServiceModel).filter_by(id=self.service[A]).update({'price': 20.0})
        db.session.commit()
        self.line_price(b, 17.0)  # un relleno que no reconstruye un cambio anterior no debe reescribir el hecho

        self.assertEqual(self.fix(), [])
        self.assertEqual(float(self.fact(b).price), 15.0)
