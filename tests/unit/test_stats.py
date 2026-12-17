"""Consultas de la API de estadísticas (#246): cifras exactas sobre un almacén construido por el ETL real (SQLite), aislamiento entre locales,
rangos, comparación, filtro de peluquero, consulta flexible y que ninguna sección lee datos personales del almacén."""
import datetime
from unittest import mock

from sqlalchemy import delete, insert

from db import db
from helpers import Stats
from helpers.error.StatsError.InvalidStatsRequestException import InvalidStatsRequestException
from helpers.WarehouseSchema import sum_capacity_day
from models.booking import BookingModel
from models.service import ServiceModel
from models.work_group import WorkGroupModel
from models.work_group_worker import WorkGroupWorkerModel
from models.worker import WorkerModel
from tests.unit.test_warehouse_etl import A, ABSENT, B, CANCELLED, CONFIRMED, DONE, EtlTestCase

TODAY = datetime.date(2030, 6, 15)  # el «hoy» del ETL en los tests del almacén
D = datetime.date


class StatsTestCase(EtlTestCase):
    """Local A con dos peluqueros y seis reservas en junio de 2030; local B con una sola, para comprobar que no se mezclan."""

    def seed(self):
        super().seed()
        group = WorkGroupModel.query.filter_by(local_id=A).first()
        w2 = WorkerModel(name='Luis', last_name=None)
        db.session.add(w2)
        db.session.flush()
        db.session.add(WorkGroupWorkerModel(work_group_id=group.id, worker_id=w2.id))
        db.session.commit()
        self.w1, self.w2 = self.worker[A], w2.id
        self.c1, self.c2, self.c3 = self.client(A, '34600000001'), self.client(A, '34600000002'), self.client(A, '34600000003')
        corte, tinte = self.service[A], self.service2[A]
        self.b1 = self.book(day=D(2030, 6, 3), hour=10, minutes=30, status=DONE, services=[corte], client=self.c1, worker=self.w1)
        self.b2 = self.book(day=D(2030, 6, 3), hour=11, minutes=90, status=DONE, services=[corte, tinte], client=self.c2, worker=self.w1)
        self.b3 = self.book(day=D(2030, 6, 5), hour=10, minutes=30, status=CANCELLED, services=[corte], client=self.c1, worker=self.w1)
        self.b4 = self.book(day=D(2030, 6, 10), hour=10, minutes=30, status=DONE, services=[corte], client=self.c1, worker=self.w2)
        self.b5 = self.book(day=D(2030, 6, 20), hour=10, minutes=30, status=CONFIRMED, services=[corte], client=self.c3, worker=self.w2)
        self.b6 = self.book(day=D(2030, 6, 20), hour=10, minutes=30, status=CONFIRMED, services=[corte], client=None, worker=self.w1)
        self.book(local_id=B, day=D(2030, 6, 3), hour=10, minutes=30, status=DONE)
        db.session.query(BookingModel).filter_by(id=self.b4).update({'client_name': 'Nombre Nuevo'})  # la reserva más reciente del cliente 1
        db.session.commit()
        self.etl()
        # capacidad: 240 min por peluquero y día de junio (el ETL no la calcula sin horario; la API solo la lee)
        with self.dw.begin() as conn:
            conn.execute(delete(sum_capacity_day).where(sum_capacity_day.c.local_id == A))
            conn.execute(insert(sum_capacity_day), [{'local_id': A, 'day': D(2030, 6, d), 'worker_id': w, 'minutes': 240}
                                                    for d in range(1, 31) for w in (self.w1, self.w2)])

    def conn(self):
        conn = self.dw.connect()
        self.addCleanup(conn.close)
        return conn

    def dashboard(self, local=A, init=D(2030, 6, 1), end=D(2030, 6, 30), bucket='day', worker=None):
        return Stats.Dashboard(self.conn(), local, Stats.Range(init, end), bucket, worker, TODAY)

    def query(self, body, local=A, init=D(2030, 6, 1), end=D(2030, 6, 30)):
        with self.dw.connect() as conn:
            return Stats.run_query(conn, local, body, TODAY, Stats.Range(init, end))


class TestKpis(StatsTestCase):

    def test_totals_revenue_and_minutes_count_only_active_bookings_but_total_counts_all(self):
        k = self.dashboard().kpis()
        self.assertEqual((k['total'], k['active'], k['cancelled']), (6, 5, 1))
        self.assertEqual((k['revenue'], k['avg_ticket'], k['booked_minutes']), (115.0, 23.0, 210))
        self.assertEqual((k['booked_minutes_to_date'], k['avg_duration_minutes']), (150, 42.0))

    def test_days_best_day_and_first_booking(self):
        k = self.dashboard().kpis()
        self.assertEqual((k['days_with_bookings'], k['bookings_per_worked_day']), (3, 1.7))
        self.assertEqual(k['best_day'], {'date': '2030-06-03', 'count': 2})
        self.assertEqual(k['first_booking'], '2030-06-03')

    def test_occupancy_is_booked_over_capacity_and_to_date_uses_only_past_days(self):
        k = self.dashboard().kpis()
        self.assertEqual(k['capacity_minutes'], 30 * 2 * 240)
        self.assertEqual((k['occupancy'], k['occupancy_to_date']), (round(210 / 14400, 4), round(150 / 7200, 4)))

    def test_occupancy_is_null_without_capacity(self):
        with self.dw.begin() as conn:
            conn.execute(delete(sum_capacity_day))
        self.assertIsNone(self.dashboard().kpis()['occupancy'])

    def test_clients_exclude_cancelled_and_unlinked_bookings(self):
        k = self.dashboard().kpis()
        self.assertEqual((k['clients'], k['new_clients'], k['repeat_clients']), (3, 3, 1))  # c1 repite; b6 no tiene cliente; b3 está cancelada

    def test_lead_days_average(self):
        self.assertEqual(self.dashboard().kpis()['lead_days_avg'], 2.0)

    def test_an_empty_range_returns_zeros_and_nulls_without_failing(self):
        k = self.dashboard(init=D(2029, 1, 1), end=D(2029, 1, 31)).kpis()
        self.assertEqual((k['total'], k['revenue'], k['avg_ticket'], k['clients']), (0, 0.0, 0.0, 0))
        self.assertEqual((k['occupancy'], k['best_day'], k['lead_days_avg'], k['bookings_per_worked_day']), (None, None, None, None))

    def test_the_worker_filter_applies_to_every_kpi(self):
        k = self.dashboard(worker=self.w1).kpis()
        self.assertEqual((k['active'], k['cancelled'], k['revenue'], k['booked_minutes']), (3, 1, 85.0, 150))
        self.assertEqual((k['clients'], k['repeat_clients']), (2, 0))
        self.assertEqual(k['capacity_minutes'], 30 * 240)

    def test_a_closed_whole_month_uses_the_frozen_client_figures(self):
        self.etl(now=datetime.datetime(2030, 8, 1, 10, 0))  # junio ya terminó hace más de 7 días: se congela
        with self.dw.begin() as conn:  # cambiar el hecho no debe cambiar un valor congelado
            from helpers.WarehouseSchema import fact_booking
            conn.execute(delete(fact_booking).where(fact_booking.c.client_ref == self.c3))
        self.assertEqual(self.dashboard().kpis()['clients'], 3)


class TestSections(StatsTestCase):

    def test_series_has_every_day_with_zeros_and_the_cancelled_ones(self):
        series = self.dashboard().series()
        self.assertEqual((len(series), series[0]['key'], series[-1]['key']), (30, '2030-06-01', '2030-06-30'))
        by_key = {p['key']: p for p in series}
        self.assertEqual(by_key['2030-06-03'], {'key': '2030-06-03', 'count': 2, 'cancelled': 0, 'revenue': 70.0, 'booked_minutes': 120})
        self.assertEqual((by_key['2030-06-05']['count'], by_key['2030-06-05']['cancelled']), (0, 1))
        self.assertEqual(by_key['2030-06-02'], {'key': '2030-06-02', 'count': 0, 'cancelled': 0, 'revenue': 0.0, 'booked_minutes': 0})

    def test_series_by_month_has_one_point_per_month_including_empty_ones(self):
        series = self.dashboard(init=D(2030, 5, 1), end=D(2030, 7, 31), bucket='month').series()
        self.assertEqual([(p['key'], p['count']) for p in series], [('2030-05', 0), ('2030-06', 5), ('2030-07', 0)])

    def test_statuses_include_every_status_even_when_empty(self):
        self.assertEqual(self.dashboard().statuses(), {'C': 2, 'P': 0, 'D': 3, 'X': 1, 'N': 0})
        self.assertEqual(self.dashboard(worker=self.w1).statuses(), {'C': 1, 'P': 0, 'D': 2, 'X': 1, 'N': 0})

    def test_weekdays_are_seven_monday_first_with_active_bookings(self):
        days = self.dashboard().weekdays()
        self.assertEqual([d['weekday'] for d in days], ['MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU'])
        by = {d['weekday']: d for d in days}
        for day, count, revenue in ((D(2030, 6, 3), 3, 85.0), (D(2030, 6, 20), 2, 30.0)):  # lunes 3 y 10; jueves 20
            code = Stats.WEEKDAYS[day.weekday()]
            self.assertEqual((by[code]['count'], by[code]['revenue']), (count, revenue), code)

    def test_hours_only_those_with_bookings(self):
        self.assertEqual(self.dashboard().hours(), [{'hour': 10, 'count': 4, 'booked_minutes': 120}, {'hour': 11, 'count': 1, 'booked_minutes': 90}])
        self.assertEqual(self.dashboard(worker=self.w2).hours(), [{'hour': 10, 'count': 2, 'booked_minutes': 60}])

    def test_services_grouped_by_name_with_revenue_per_hour(self):
        services = self.dashboard().services()
        self.assertEqual([s['name'] for s in services], ['Corte', 'Tinte'])
        self.assertEqual((services[0]['count'], services[0]['revenue'], services[0]['booked_minutes'], services[0]['revenue_per_hour']), (5, 75.0, 150, 30.0))
        self.assertEqual((services[1]['count'], services[1]['revenue'], services[1]['revenue_per_hour']), (1, 40.0, 40.0))
        self.assertEqual([(s['name'], s['count']) for s in self.dashboard(worker=self.w2).services()], [('Corte', 2)])

    def test_workers_with_occupancy_and_names(self):
        workers = self.dashboard().workers()
        self.assertEqual([(w['id'], w['name'], w['last_name'], w['count'], w['revenue']) for w in workers],
                         [(self.w1, 'Eva', 'Flores', 3, 85.0), (self.w2, 'Luis', None, 2, 30.0)])
        self.assertEqual((workers[0]['occupancy'], workers[1]['occupancy']), (round(150 / 7200, 4), round(60 / 7200, 4)))

    def test_top_clients_ordered_with_the_most_recent_name_and_no_identifiers(self):
        top = self.dashboard().top_clients()
        self.assertEqual([(c['name'], c['count'], c['revenue'], c['last_day']) for c in top],
                         [('Nombre Nuevo', 2, 30.0, '2030-06-10'), ('Secreto', 1, 55.0, '2030-06-03'), ('Secreto', 1, 15.0, '2030-06-20')])
        self.assertEqual(set(top[0]), {'name', 'count', 'revenue', 'last_day'})  # ni id, ni teléfono, ni correo

    def test_a_client_without_bookings_left_shows_as_anonymised(self):
        db.session.query(BookingModel).filter_by(client_id=self.c3).update({'client_id': None, 'client_name': None})
        db.session.commit()
        names = Stats.client_names(A, [self.c3, self.c1])
        self.assertNotIn(self.c3, names)
        self.assertEqual(names[self.c1], 'Nombre Nuevo')

    def test_client_names_never_cross_locals(self):
        other = self.client(B, '34600000009')
        self.assertEqual(Stats.client_names(B, [self.c1, other]), {})

    def test_service_pairs_count_services_booked_together(self):
        self.assertEqual(self.dashboard().service_pairs(), [{'a': 'Corte', 'b': 'Tinte', 'count': 1}])
        self.assertEqual(self.dashboard(worker=self.w1).service_pairs(), [{'a': 'Corte', 'b': 'Tinte', 'count': 1}])
        self.assertEqual(self.dashboard(worker=self.w2).service_pairs(), [])

    def test_reminders_consent_counts_active_bookings_without_answer_as_unknown(self):
        r = self.dashboard().reminders()
        self.assertEqual((r['by_channel'], r['consent']), ([], {'accepted': 0, 'rejected': 0, 'unknown': 5}))

    def test_unassigned_bookings_are_filterable_with_worker_zero(self):
        orphan = self.book(day=D(2030, 6, 12), hour=15, status=CONFIRMED, worker=None)
        self.etl()
        self.assertEqual(self.dashboard(worker=0).kpis()['active'], 1)
        self.assertEqual(self.dashboard(worker=0).statuses()['C'], 1)
        self.assertEqual([w['id'] for w in self.dashboard().workers()].count(0), 1)
        self.assertIsNotNone(orphan)


class TestOrigins(StatsTestCase):
    """Reservas e ingresos por quién las creó (#248)."""

    def setUp(self):
        super().setUp()
        self.book(day=D(2030, 6, 12), hour=14, origin='S', services=[self.service2[A]], worker=self.w1)   # 40 €
        self.book(day=D(2030, 6, 13), hour=14, origin='O', worker=self.w2)                                   # 15 €
        self.book(day=D(2030, 6, 14), hour=14, origin='S', status=CANCELLED, worker=self.w1)                 # no cuenta
        self.book(day=D(2030, 6, 15), hour=14, origin='S', status=ABSENT, worker=self.w1)                    # no cuenta
        self.book(local_id=B, day=D(2030, 6, 12), hour=15, origin='O')                                       # otro local
        self.etl()

    def test_the_active_bookings_and_revenue_are_split_by_origin(self):
        out = {o['origin']: (o['count'], o['revenue']) for o in self.dashboard().origins()}
        self.assertEqual(out, {'W': (5, 115.0), 'S': (1, 40.0), 'O': (1, 15.0)})

    def test_the_origins_add_up_to_the_active_bookings(self):
        d = self.dashboard()
        self.assertEqual(sum(o['count'] for o in d.origins()), d.kpis()['active'])
        self.assertEqual(round(sum(o['revenue'] for o in d.origins()), 2), d.kpis()['revenue'])

    def test_the_worker_filter_applies(self):
        out = {o['origin']: o['count'] for o in self.dashboard(worker=self.w1).origins()}
        self.assertEqual(out, {'W': 3, 'S': 1})

    def test_another_local_is_not_mixed(self):
        self.assertEqual({o['origin']: o['count'] for o in self.dashboard(local=B).origins()}, {'W': 1, 'O': 1})

    def test_a_range_without_bookings_is_empty(self):
        self.assertEqual(self.dashboard(init=D(2029, 1, 1), end=D(2029, 1, 31)).origins(), [])


class TestAbsences(StatsTestCase):
    """Ausentes (#249): ni activas ni ingreso; cuentan aparte (`no_shows`, `no_show_rate`, `lost_revenue`) y por casilla de recordatorios."""

    def setUp(self):
        super().setUp()
        corte, tinte = self.service[A], self.service2[A]
        self.n1 = self.book(day=D(2030, 6, 12), hour=14, status=ABSENT, services=[corte], client=self.c1, worker=self.w1)   # 15 €, pasada
        self.n2 = self.book(day=D(2030, 6, 13), hour=14, status=ABSENT, services=[tinte], client=self.c2, worker=self.w2)   # 40 €, pasada
        self.etl()

    def test_an_absence_is_not_active_nor_revenue_but_is_in_the_total_and_has_its_own_figures(self):
        k = self.dashboard().kpis()
        self.assertEqual((k['active'], k['revenue'], k['cancelled']), (5, 115.0, 1))  # igual que sin las ausencias
        self.assertEqual((k['total'], k['no_shows'], k['lost_revenue']), (8, 2, 55.0))
        self.assertEqual(k['no_show_rate'], round(2 / 7, 4))

    def test_the_worker_filter_applies_to_the_absences(self):
        k = self.dashboard(worker=self.w1).kpis()
        self.assertEqual((k['no_shows'], k['lost_revenue'], k['no_show_rate']), (1, 15.0, round(1 / 4, 4)))
        k = self.dashboard(worker=self.w2).kpis()
        self.assertEqual((k['no_shows'], k['lost_revenue']), (1, 40.0))

    def test_the_statuses_include_the_absent_ones(self):
        self.assertEqual(self.dashboard().statuses()['N'], 2)
        self.assertEqual(self.dashboard(worker=self.w2).statuses()['N'], 1)

    def test_a_range_without_absences_has_zero_and_no_rate(self):
        k = self.dashboard(init=D(2029, 1, 1), end=D(2029, 1, 31)).kpis()
        self.assertEqual((k['no_shows'], k['lost_revenue'], k['no_show_rate']), (0, 0.0, None))
        k = self.dashboard(init=D(2030, 6, 1), end=D(2030, 6, 9)).kpis()
        self.assertEqual((k['no_shows'], k['no_show_rate']), (0, 0.0))

    def test_the_absences_do_not_enter_the_series_the_hours_or_the_services(self):
        d = self.dashboard()
        self.assertEqual(sum(p['count'] for p in d.series()), 5)
        self.assertNotIn(14, [h['hour'] for h in d.hours()])
        self.assertEqual(sum(s['count'] for s in d.services()), 6)

    def test_the_no_show_rate_is_split_by_the_reminder_checkbox(self):
        with self.dw.begin() as conn:
            from helpers.WarehouseSchema import fact_booking
            conn.execute(fact_booking.update().where(fact_booking.c.booking_id == self.n1).values(reminder_consent='A'))
        out = self.dashboard().reminders()['no_show_by_consent']
        self.assertEqual(out['accepted'], {'bookings': 1, 'no_shows': 1, 'rate': 1.0})
        self.assertEqual(out['rejected'], {'bookings': 0, 'no_shows': 0, 'rate': None})
        self.assertEqual((out['unknown']['bookings'], out['unknown']['no_shows']), (4, 1))  # b1, b2, b4 (hechas) y n2; las futuras no cuentan

    def test_the_absent_ones_are_not_top_clients_visits(self):
        # c1 tiene 2 visitas activas (b1, b4) y c2 y c3 una; las ausencias de c1 y c2 no suman
        self.assertEqual(sorted(c['count'] for c in self.dashboard().top_clients()), [1, 1, 2])


class TestIsolationAndPrivacy(StatsTestCase):

    def test_each_local_only_sees_its_own_data(self):
        self.assertEqual(self.dashboard(local=B).kpis()['active'], 1)
        self.assertEqual(self.dashboard(local=A).kpis()['active'], 5)
        self.assertEqual([c['name'] for c in self.dashboard(local=B).top_clients()], [])  # B no tiene clientes enlazados
        self.assertEqual(self.dashboard(local='c' * 32).kpis()['total'], 0)

    def test_the_dashboard_never_reads_the_operational_booking_table_except_for_client_names(self):
        calls = []
        from sqlalchemy import event
        engine = db.session.get_bind()

        def count(conn, cursor, statement, *a, **k):
            calls.append(statement)

        event.listen(engine, 'before_cursor_execute', count)
        try:
            d = self.dashboard()
            for section in ('kpis', 'series', 'statuses', 'weekdays', 'hours', 'services', 'workers', 'service_pairs', 'reminders', 'origins'):
                getattr(d, section)()
            self.assertEqual([s for s in calls if 'FROM booking' in s and 'fact_booking' not in s], [])
            d.top_clients()
            self.assertTrue(any('FROM booking' in s and 'fact_booking' not in s for s in calls))  # solo los 8 nombres
        finally:
            event.remove(engine, 'before_cursor_execute', count)

    def test_no_section_exposes_a_phone_or_an_email(self):
        d = self.dashboard()
        payload = str({s: getattr(d, s)() for s in ('kpis', 'series', 'statuses', 'weekdays', 'hours', 'services', 'workers', 'top_clients', 'service_pairs', 'reminders', 'origins')})
        for secret in ('600111222', 'secreto@example.com', 'no copiar'):
            self.assertNotIn(secret, payload)


class TestRanges(StatsTestCase):

    def resolve(self, init=None, end=None, bucket=None):
        with self.dw.connect() as conn:
            return Stats.resolve_range(conn, A, init, end, bucket, TODAY)

    def test_defaults_are_first_booking_to_today_plus_sixty_days(self):
        rng, bucket, total = self.resolve()
        self.assertEqual((rng.init, rng.end, bucket, total), (D(2030, 6, 3), D(2030, 8, 14), 'month', True))

    def test_the_time_of_day_is_ignored_and_both_formats_are_accepted(self):
        rng, bucket, total = self.resolve('2030-06-01 00:00:00', '2030-06-07')
        self.assertEqual((rng.init, rng.end, bucket, total), (D(2030, 6, 1), D(2030, 6, 7), 'day', False))

    def test_invalid_ranges_are_refused(self):
        for init, end, bucket in (('2030-06-10', '2030-06-01', None), ('junio', None, None), ('2030-06-01', '2031-12-31', 'day'),
                                  ('2010-01-01', '2030-06-01', 'month')):
            with self.subTest(init=init, end=end, bucket=bucket), self.assertRaises(InvalidStatsRequestException):
                self.resolve(init, end, bucket)

    def test_limits_come_from_the_configuration(self):
        with mock.patch.object(Stats.g, 'STATS_MAX_DAYS', 10):
            with self.assertRaises(InvalidStatsRequestException):
                self.resolve('2030-06-01', '2030-06-30', 'day')

    def test_previous_range_rules(self):
        month = Stats.previous_range(Stats.Range(D(2030, 6, 1), D(2030, 6, 30)))
        year = Stats.previous_range(Stats.Range(D(2030, 1, 1), D(2030, 12, 31)))
        free = Stats.previous_range(Stats.Range(D(2030, 6, 10), D(2030, 6, 16)))
        march = Stats.previous_range(Stats.Range(D(2030, 3, 1), D(2030, 3, 31)))
        self.assertEqual((month.init, month.end, month.rule), (D(2030, 5, 1), D(2030, 5, 31), 'previous_month'))
        self.assertEqual((year.init, year.end, year.rule), (D(2029, 1, 1), D(2029, 12, 31), 'previous_year'))
        self.assertEqual((free.init, free.end, free.rule), (D(2030, 6, 3), D(2030, 6, 9), 'previous_period'))
        self.assertEqual((march.init, march.end), (D(2030, 2, 1), D(2030, 2, 28)))  # febrero: la longitud cambia, no se compara «por días»

    def test_sections_default_validate_and_keep_a_stable_order(self):
        self.assertEqual(Stats.parse_sections(None), list(Stats.DEFAULT_SECTIONS))
        self.assertEqual(Stats.parse_sections('services, kpis,kpis'), ['kpis', 'services'])
        for bad in ('kpis,nope', ',', 'kpis;services'):
            with self.subTest(bad=bad), self.assertRaises(InvalidStatsRequestException):
                Stats.parse_sections(bad)

    def test_build_dashboard_computes_only_the_requested_sections_and_the_comparison(self):
        with self.dw.connect() as conn:
            data = Stats.build_dashboard(conn, A, Stats.Range(D(2030, 6, 1), D(2030, 6, 30)), 'day', None, TODAY, ['kpis', 'statuses'], 'previous')
        self.assertEqual(set(data), {'range', 'kpis', 'statuses', 'compare'})
        self.assertEqual((data['compare']['range']['rule'], data['compare']['kpis']['total']), ('previous_month', 0))

    def test_the_total_view_is_never_compared(self):
        with self.dw.connect() as conn:
            data = Stats.build_dashboard(conn, A, Stats.Range(D(2030, 6, 3), D(2030, 8, 14)), 'month', None, TODAY, ['kpis'], 'previous', total_view=True)
        self.assertNotIn('compare', data)


class TestQuery(StatsTestCase):

    def test_totals_without_group_by(self):
        r = self.query({'metrics': ['bookings', 'cancelled', 'revenue', 'booked_minutes', 'avg_ticket']})
        self.assertEqual((r['columns'], r['rows']), (['bookings', 'cancelled', 'revenue', 'booked_minutes', 'avg_ticket'], [[5, 1, 115.0, 210, 23.0]]))

    def test_group_by_month_and_by_week_only_shows_periods_with_data(self):
        self.assertEqual(self.query({'metrics': ['bookings'], 'group_by': ['month']})['rows'], [['2030-06', 5]])
        weeks = self.query({'metrics': ['bookings'], 'group_by': ['week']})['rows']
        self.assertEqual(weeks, [['2030-06-03', 2], ['2030-06-10', 1], ['2030-06-17', 2]])  # la semana empieza en lunes

    def test_group_by_weekday_follows_week_order(self):
        rows = self.query({'metrics': ['bookings'], 'group_by': ['weekday']})['rows']
        self.assertEqual([r[0] for r in rows], sorted((r[0] for r in rows), key=Stats.WEEKDAYS.index))
        self.assertEqual(sum(r[1] for r in rows), 5)

    def test_group_by_worker_returns_ids_and_labels_with_occupancy(self):
        r = self.query({'metrics': ['bookings', 'occupancy'], 'group_by': ['worker']})
        self.assertEqual(r['rows'], [[self.w1, 3, round(150 / 7200, 4)], [self.w2, 2, round(60 / 7200, 4)]])
        self.assertEqual(r['labels']['worker'], {str(self.w1): 'Eva Flores', str(self.w2): 'Luis'})

    def test_group_by_service_and_month_and_service_filter(self):
        r = self.query({'metrics': ['bookings', 'revenue', 'avg_ticket'], 'group_by': ['month', 'service']})
        self.assertEqual(sorted(r['rows']), sorted([['2030-06', self.service[A], 5, 75.0, 15.0], ['2030-06', self.service2[A], 1, 40.0, 40.0]]))
        self.assertEqual(r['labels']['service'], {str(self.service[A]): 'Corte', str(self.service2[A]): 'Tinte'})
        only = self.query({'metrics': ['bookings'], 'filters': {'service_id': self.service2[A]}})
        self.assertEqual(only['rows'], [[1]])

    def test_group_by_worker_and_service_and_the_worker_filter(self):
        r = self.query({'metrics': ['bookings', 'revenue'], 'group_by': ['worker', 'service'], 'filters': {'worker_id': self.w2}})
        self.assertEqual(r['rows'], [[self.w2, self.service[A], 2, 30.0]])

    def test_group_by_day_and_worker_uses_the_day_summary(self):
        r = self.query({'metrics': ['bookings'], 'group_by': ['day', 'worker'], 'filters': {'worker_id': self.w1}})
        self.assertEqual(r['rows'], [['2030-06-03', self.w1, 2], ['2030-06-20', self.w1, 1]])

    def test_group_by_hour_and_by_status(self):
        self.assertEqual(self.query({'metrics': ['bookings', 'booked_minutes'], 'group_by': ['hour']})['rows'], [[10, 4, 120], [11, 1, 90]])
        self.assertEqual(self.query({'metrics': ['bookings'], 'group_by': ['status']})['rows'], [['C', 2], ['D', 3], ['X', 1]])
        self.assertEqual(self.query({'metrics': ['bookings'], 'group_by': ['status'], 'filters': {'status': ['X', 'C']}})['rows'], [['C', 2], ['X', 1]])

    def test_order_limit_and_truncation(self):
        r = self.query({'metrics': ['revenue'], 'group_by': ['day'], 'order_by': {'metric': 'revenue', 'direction': 'desc'}, 'limit': 1})
        self.assertEqual((r['rows'], r['total_rows'], r['truncated']), ([['2030-06-03', 70.0]], 3, True))

    def test_the_row_limit_has_a_hard_cap(self):
        with mock.patch.object(Stats.g, 'STATS_QUERY_MAX_ROWS', 2):
            r = self.query({'metrics': ['bookings'], 'group_by': ['day'], 'limit': 400})
        self.assertEqual((len(r['rows']), r['truncated']), (2, True))

    def test_unsupported_combinations_list_the_valid_ones(self):
        for body in ({'metrics': ['revenue'], 'group_by': ['hour']}, {'metrics': ['bookings'], 'group_by': ['hour', 'service']},
                     {'metrics': ['occupancy'], 'group_by': ['service']}, {'metrics': ['bookings'], 'filters': {'status': ['X'], 'worker_id': 1}}):
            with self.subTest(body=body), self.assertRaises(InvalidStatsRequestException) as ctx:
                self.query(body)
            self.assertIn('combination', str(ctx.exception))
        for body in ({'metrics': ['bookings'], 'group_by': ['day', 'month']}, {'metrics': ['bookings'], 'group_by': ['day', 'day']},
                     {'metrics': ['bookings'], 'group_by': ['service', 'worker', 'day']}, {'metrics': []}):
            with self.subTest(body=body), self.assertRaises(InvalidStatsRequestException):
                self.query(body)
        with self.assertRaises(InvalidStatsRequestException) as ctx:
            self.query({'metrics': ['revenue'], 'group_by': ['hour']})
        self.assertIn('Valid ones', str(ctx.exception))

    def test_order_by_a_metric_that_was_not_requested_is_refused(self):
        with self.assertRaises(InvalidStatsRequestException):
            self.query({'metrics': ['bookings'], 'group_by': ['day'], 'order_by': {'metric': 'revenue'}})

    def test_every_published_combination_actually_runs(self):
        samples = {'time': 'month', 'weekday': 'weekday', 'worker': 'worker', 'service': 'service', 'status': 'status', 'hour': 'hour'}
        for combo in Stats.describe_combinations():
            kinds = [{'day|week|month|year': 'time'}.get(k, k) for k in combo['group_by']]
            body = {'metrics': combo['metrics'], 'group_by': [samples[k] for k in kinds]}
            with self.subTest(combo=combo):
                result = self.query(body)
                self.assertEqual(result['columns'], body['group_by'] + body['metrics'])


class TestCatalog(StatsTestCase):

    def test_catalog_publishes_the_lists_limits_and_freshness(self):
        with self.dw.connect() as conn:
            c = Stats.build_catalog(conn, A)
        self.assertEqual(c['first_day'], '2030-06-03')
        self.assertIsNotNone(c['warehouse_synced_at'])
        self.assertEqual(c['dashboard']['sections'], list(Stats.SECTIONS))
        self.assertEqual(c['query']['metrics'], list(Stats.METRICS))
        self.assertEqual(c['limits']['max_days_bucket_day'], Stats.g.STATS_MAX_DAYS)
        self.assertTrue(c['query']['combinations'])

    def test_catalog_of_a_local_without_data(self):
        with self.dw.connect() as conn:
            self.assertIsNone(Stats.build_catalog(conn, 'c' * 32)['first_day'])
