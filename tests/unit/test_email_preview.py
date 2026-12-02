"""Vista previa de un correo (#189): resumen, barras de cuota, aviso del proveedor usado, plantilla inyectada y seguridad del destino.
Sin BD ni SMTP real: se falsean el modelo, el renderizado y el envío."""
import datetime
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import EmailController
from helpers import EmailPreview as ep
from scripts import send_reminder_preview as script
from tests.unit.test_email_controller import NOW, SenderTestCase, settings, smtp

D = datetime.datetime
MOMENT = D(2030, 1, 15, 12, 0)


class TestMaskEmail(unittest.TestCase):

    def test_keeps_only_the_first_letter_and_the_domain(self):
        self.assertEqual(ep.mask_email('Ana.Perez@gmail.com'), 'A***@gmail.com')

    def test_missing_or_malformed_addresses_do_not_break_the_summary(self):
        self.assertEqual(ep.mask_email(None), '(sin correo)')
        self.assertEqual(ep.mask_email('nonsense'), '(sin correo)')


class TestQuotaBar(unittest.TestCase):

    def test_half_full(self):
        self.assertEqual(ep.quota_bar(5000, 10000), '[' + '█' * 10 + '░' * 10 + '] 50% (5.000/10.000)')

    def test_empty_and_full(self):
        self.assertEqual(ep.quota_bar(0, 100), '[' + '░' * 20 + '] 0% (0/100)')
        self.assertEqual(ep.quota_bar(100, 100), '[' + '█' * 20 + '] 100% (100/100)')

    def test_a_tiny_use_is_not_drawn_as_zero(self):
        self.assertTrue(ep.quota_bar(1, 10000).startswith('[█░'))

    def test_over_the_limit_does_not_overflow_the_bar(self):
        bar = ep.quota_bar(150, 100)

        self.assertEqual(bar.count('█'), 20)
        self.assertIn('150%', bar)

    def test_without_a_limit_it_says_so(self):
        self.assertEqual(ep.quota_bar(3200, None), '[sin límite] (3.200 enviados)')
        self.assertEqual(ep.quota_bar(7, 0), '[sin límite] (7 enviados)')


class TestProviderQuotas(unittest.TestCase):

    def quotas(self, *providers):
        return ep.provider_quotas(settings(*providers), MOMENT)

    def test_reads_day_and_month_of_each_provider(self):
        q = self.quotas(smtp('p1', priority=1, max_send_per_day=100, send_per_day=40, max_send_per_month=1000, send_per_month=300,
                             reset_send_per_day=D(2030, 1, 16), reset_send_per_month=D(2030, 2, 1)))[0]

        self.assertEqual((q.name, q.priority), ('p1', 1))
        self.assertEqual((q.day.used, q.day.limit, q.day.resets), (40, 100, D(2030, 1, 16)))
        self.assertEqual((q.month.used, q.month.limit), (300, 1000))

    def test_an_expired_period_shows_zero_like_the_next_send_would_reset_it(self):
        q = self.quotas(smtp(max_send_per_day=100, send_per_day=99, reset_send_per_day=D(2030, 1, 15, 11, 0)))[0]

        self.assertEqual((q.day.used, q.day.resets), (0, None))

    def test_a_provider_without_a_limit_has_no_cap(self):
        q = self.quotas(smtp(send_per_day=12))[0]

        self.assertIsNone(q.day.limit)
        self.assertEqual(q.day.used, 12)

    def test_no_providers(self):
        self.assertEqual(self.quotas(), [])


class TestOnProviderCallback(SenderTestCase):
    """`mail_local_sender` informa de qué proveedor envió, sin cambiar lo demás."""

    def test_the_callback_receives_the_provider_that_sent(self):
        p1, p2 = smtp('p1', max_send_per_day=1, send_per_day=1, reset_send_per_day=NOW.replace(tzinfo=None) + datetime.timedelta(days=1)), smtp('p2')
        used = []

        self.assertTrue(self.send(p1, p2, on_provider=used.append))

        self.assertEqual([p.name for p in used], ['p2'])

    def test_it_is_not_called_when_nothing_was_sent(self):
        self.sent.return_value = False
        used = []

        self.assertFalse(self.send(smtp('p1'), on_provider=used.append))

        self.assertEqual(used, [])

    def test_without_a_callback_nothing_changes(self):
        self.assertTrue(self.send(smtp('p1')))


class TestRenderWithInjectedTemplate(unittest.TestCase):
    """`render_page` con `template_text` no lee el fichero del local."""

    def test_the_given_text_is_used_and_the_page_file_is_not_read(self):
        local = SimpleNamespace(id='L' * 32, name='Salon', address='Calle 1', location='Europe/Madrid')
        local_settings = SimpleNamespace(confirmation_link='', cancel_link='https://x/{booking_token}', update_link='', maps='',
                                         phone_contact='', email_contact='', booking_timeout=None, website='', whatsapp='')
        booking = SimpleNamespace(client_name='Ana', datetime_init=D(2030, 6, 2, 12, 0), comment='', services=[SimpleNamespace(name='Corte')],
                                  total_price=15.0, worker=SimpleNamespace(name='Luis', last_name=None), uuid_log='u')
        with mock.patch.object(EmailController, 'generateFileResponse', side_effect=AssertionError('no debe leerse')):
            body, subject = EmailController.render_page(local, local_settings, booking, 'TOK', 'email_reminder.html',
                                                        template_text='<title>Hola {client_name}</title><a href="{cancel_link}">x</a>')

        self.assertEqual(subject, 'Hola Ana')
        self.assertIn('href="https://x/TOK"', body)


def fake_booking():
    return SimpleNamespace(
        id=11665, local_id='L' * 32, client_name='Ana', client_email='ana.perez@gmail.com', datetime_init=D(2030, 6, 2, 20, 0),
        datetime_end=D(2030, 6, 2, 20, 30), total_price=15.0, status=SimpleNamespace(status='C'),
        services=[SimpleNamespace(name='Corte')], worker=SimpleNamespace(name='Luis', last_name='P'))


class PreviewTestCase(unittest.TestCase):

    def setUp(self):
        self.provider = smtp('ovh', priority=1, max_send_per_day=100, send_per_day=10, host='smtp.ovh.net',
                             reset_send_per_day=D(2030, 1, 16), reset_send_per_month=D(2030, 2, 1))
        self.local_settings = settings(self.provider)
        self.local = SimpleNamespace(id='L' * 32, name='Salon', location='Europe/Madrid', local_settings=self.local_settings)
        self.booking = fake_booking()
        self.render = mock.Mock(return_value=('<html>cuerpo</html>', 'Asunto de prueba'))
        self.sender = mock.Mock(side_effect=lambda ls, to, subject, body, kind, name, location_local, on_provider: on_provider(self.provider) or True)
        self.tokens = mock.Mock(return_value='REAL-TOKEN')
        reminder_settings = SimpleNamespace(unsubscribe_link='https://web/baja/{booking_token}')
        for name, value in (('BookingModel', mock.Mock(query=mock.Mock(get=lambda i: self.booking if i == 11665 else None))),
                            ('LocalModel', mock.Mock(query=mock.Mock(get=lambda i: self.local))),
                            ('get_reminder_settings', mock.Mock(return_value=reminder_settings)),
                            ('render_page', self.render), ('mail_local_sender', self.sender), ('generateTokens', self.tokens),
                            ('calculateExpireBookingToken', mock.Mock(return_value=datetime.timedelta(days=1))),
                            ('now', mock.Mock(return_value=NOW))):
            patcher = mock.patch.object(ep, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_preview(self, **kwargs):
        args = dict(booking_id=11665, to='me@example.com')
        args.update(kwargs)
        return ep.run_preview(**args)


class TestRunPreview(PreviewTestCase):

    def test_sends_only_to_the_given_address_never_to_the_client(self):
        self.run_preview()

        self.assertEqual(self.sender.call_args.args[1], 'me@example.com')
        self.assertNotIn('ana.perez@gmail.com', self.sender.call_args.args)

    def test_the_summary_shows_booking_destination_template_provider_and_quota_bars(self):
        text = self.run_preview()

        for expected in ('ENVIADO', '11665', 'Corte', 'con Luis P', '02/06/2030 20:00', 'a***@gmail.com', 'me@example.com',
                         'Asunto de prueba', 'la desplegada en este servidor', 'ovh (smtp.ovh.net:587, remitente ovh@x.com)',
                         '→ 1. ovh', '10% (10/100)', '[sin límite]'):
            self.assertIn(expected, text)
        self.assertNotIn('ana.perez@gmail.com', text)

    def test_the_unsubscribe_link_of_the_local_is_passed_to_the_render(self):
        self.run_preview()

        self.assertEqual(self.render.call_args.kwargs['unsubscribe_link'], 'https://web/baja/{booking_token}')

    def test_default_links_use_a_placeholder_and_write_no_token(self):
        text = self.run_preview()

        self.tokens.assert_not_called()
        self.assertEqual(self.render.call_args.args[3], ep.PLACEHOLDER_TOKEN)
        self.assertIn('de relleno', text)

    def test_real_links_generate_a_booking_token(self):
        text = self.run_preview(real_links=True)

        self.assertEqual(self.render.call_args.args[3], 'REAL-TOKEN')
        self.assertIn('reales', text)

    def test_dry_run_neither_sends_nor_claims_to_have_sent(self):
        text = self.run_preview(dry_run=True)

        self.sender.assert_not_called()
        self.assertIn('SIMULACIÓN', text)
        self.assertNotIn('ENVIADO', text)

    def test_a_failed_send_is_reported_as_such(self):
        self.sender.side_effect = None
        self.sender.return_value = False

        text = self.run_preview()

        self.assertIn('NO SE HA PODIDO ENVIAR', text)
        self.assertIn('(ninguno)', text)

    def test_page_names_map_to_the_configured_page_files(self):
        self.run_preview(page='confirmed')

        self.assertEqual(self.render.call_args.args[4], ep.PAGES['confirmed']())


class TestTemplateFile(PreviewTestCase):

    def test_a_local_file_replaces_the_deployed_template(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'email_reminder.html')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('<title>x</title>hola')

            text = self.run_preview(template_path=path)

        self.assertEqual(self.render.call_args.kwargs['template_text'], '<title>x</title>hola')
        self.assertIn('fichero local', text)
        self.assertIn(path, text)

    def test_a_missing_file_is_a_clear_error(self):
        with self.assertRaises(ep.PreviewError):
            self.run_preview(template_path='/no/existe.html')

        self.sender.assert_not_called()

    def test_save_html_writes_the_rendered_body(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'vista.html')

            self.run_preview(dry_run=True, save_html=path)

            with open(path, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), '<html>cuerpo</html>')


class TestUsageErrors(PreviewTestCase):

    def test_unknown_booking(self):
        with self.assertRaises(ep.PreviewError):
            self.run_preview(booking_id=1)

    def test_destination_must_look_like_an_email(self):
        for bad in ('', 'nonsense', 'a b@c.com', None):
            with self.assertRaises(ep.PreviewError, msg=repr(bad)):
                self.run_preview(to=bad)
        self.sender.assert_not_called()

    def test_unknown_page(self):
        with self.assertRaises(ep.PreviewError):
            self.run_preview(page='nope')

    def test_a_template_that_cannot_render_is_an_error_not_a_send(self):
        self.render.return_value = False

        with self.assertRaises(ep.PreviewError):
            self.run_preview()

        self.sender.assert_not_called()


class TestScript(unittest.TestCase):

    def test_required_arguments(self):
        with self.assertRaises(SystemExit):
            script.parse_args(['--booking', '1'])
        with self.assertRaises(SystemExit):
            script.parse_args(['--to', 'me@example.com'])

    def test_defaults_are_the_safe_ones(self):
        args = script.parse_args(['--booking', '5', '--to', 'me@example.com'])

        self.assertEqual((args.page, args.template, args.real_links, args.dry_run, args.save_html),
                         ('reminder', None, False, False, None))

    def test_unknown_pages_are_rejected_by_the_parser(self):
        with self.assertRaises(SystemExit):
            script.parse_args(['--booking', '5', '--to', 'x@y.com', '--page', 'nope'])


if __name__ == '__main__':
    unittest.main()
