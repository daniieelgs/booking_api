"""Correo de recordatorio (F1.7): tipo, marcadores, enlace de baja con token y bloque opcional, y que el resto de correos no cambia.
Sin BD: la plantilla se inyecta en lugar de leerla de los ficheros públicos del local."""
import datetime
import re
import unittest
from types import SimpleNamespace
from unittest import mock

import globals as app_globals
from helpers import EmailController as ec

TEMPLATE = """<html><head><title>Recordatorio en {local_name}</title></head><body>
<p>Hola {client_name}, el {date} a las {time}: {service} con {worker} ({cost} €).</p>
<a href="{cancel_link}">Cancelar</a> <a href="{update_link}">Cambiar</a>
<!-- UNSUBSCRIBE:START -->
<p class="baja"><a href="{unsubscribe_link}">No quiero recibir más recordatorios</a></p>
<!-- UNSUBSCRIBE:END -->
<p>{address} {phone_contact} {email_contact} {website} {uuid_log}</p>
</body></html>"""

LOCAL = SimpleNamespace(id='L' * 32, name='Salon Test', address='Calle Falsa 1')
SETTINGS = SimpleNamespace(
    confirmation_link='https://example.com/confirm/{booking_token}', cancel_link='https://example.com/cancel/{booking_token}',
    update_link='https://example.com/update/{booking_token}', maps='https://maps.example.com/x', phone_contact='600000000',
    email_contact='info@example.com', booking_timeout=None, website='https://example.com', whatsapp='https://wa.example.com')
BOOKING = SimpleNamespace(client_name='Ana', datetime_init=datetime.datetime(2030, 6, 2, 12, 0), comment='',
                          services=[SimpleNamespace(name='Corte')], total_price=15.0,
                          worker=SimpleNamespace(name='Luis', last_name='P'), uuid_log='u-1')
LINK = 'https://example.com/baja/aaaa/{booking_token}'


def render(link='', template=TEMPLATE, token='TOK123'):
    response = SimpleNamespace(get_data=lambda: template.encode('utf-8'))
    with mock.patch.object(ec, 'generateFileResponse', return_value=response):
        return ec.render_page(LOCAL, SETTINGS, BOOKING, token, 'pages/email_reminder.html', unsubscribe_link=link)


class TestRenderWithUnsubscribeLink(unittest.TestCase):

    def test_the_link_carries_the_booking_token(self):
        body, _ = render(LINK)

        self.assertIn('href="https://example.com/baja/aaaa/TOK123"', body)
        self.assertIn('No quiero recibir más recordatorios', body)

    def test_the_cancel_link_carries_the_same_token(self):
        body, _ = render(LINK)

        self.assertIn('href="https://example.com/cancel/TOK123"', body)

    def test_every_marker_is_replaced(self):
        body, subject = render(LINK)

        self.assertEqual(re.findall(r'\{[a-z_\-]+\}', body), [])
        self.assertEqual(subject, 'Recordatorio en Salon Test')
        self.assertIn('Hola Ana, el 02/06/2030 a las 12:00: Corte con Luis P (15.0 €).', body)

    def test_the_token_is_not_hardcoded(self):
        body, _ = render(LINK, token='OTHER')

        self.assertIn('/baja/aaaa/OTHER"', body)
        self.assertNotIn('TOK123', body)


class TestRenderWithoutUnsubscribeLink(unittest.TestCase):

    def test_the_whole_block_disappears(self):
        for link in ('', None):
            body, _ = render(link)

            self.assertNotIn('No quiero recibir', body)
            self.assertNotIn('UNSUBSCRIBE', body)
            self.assertNotIn('{unsubscribe_link}', body)
            self.assertNotIn('class="baja"', body)

    def test_the_rest_of_the_mail_is_intact(self):
        body, _ = render('')

        self.assertIn('href="https://example.com/cancel/TOK123"', body)
        self.assertIn('Hola Ana', body)
        self.assertIn('info@example.com', body)

    def test_a_template_without_the_block_renders_the_same_with_or_without_link(self):
        plain = TEMPLATE.split('<!-- UNSUBSCRIBE:START -->')[0] + TEMPLATE.split('<!-- UNSUBSCRIBE:END -->')[1]

        self.assertEqual(render('', plain), render(LINK, plain))

    def test_the_marker_comments_may_have_any_spacing(self):
        template = TEMPLATE.replace('<!-- UNSUBSCRIBE:START -->', '<!--UNSUBSCRIBE:START-->').replace(
            '<!-- UNSUBSCRIBE:END -->', '<!--   UNSUBSCRIBE:END   -->')

        body, _ = render('', template)

        self.assertNotIn('No quiero recibir', body)

    def test_a_comment_inside_the_block_does_not_break_the_removal(self):
        template = TEMPLATE.replace('<p class="baja">', '<!-- nota interna -->\n<p class="baja">')

        body, _ = render('', template)

        self.assertNotIn('nota interna', body)
        self.assertNotIn('baja', body.replace('Hola', ''))


class TestOtherEmailsAreUntouched(unittest.TestCase):

    def test_a_page_without_the_marker_renders_exactly_as_before(self):
        template = '<title>Confirmada</title><a href="{cancel_link}">x</a> {client_name}'
        response = SimpleNamespace(get_data=lambda: template.encode('utf-8'))

        with mock.patch.object(ec, 'generateFileResponse', return_value=response):
            body, subject = ec.render_page(LOCAL, SETTINGS, BOOKING, 'TOK', 'pages/email_confirmed.html')

        self.assertEqual((subject, body), ('Confirmada', '<title>Confirmada</title><a href="https://example.com/cancel/TOK">x</a> Ana'))

    def test_the_other_types_keep_their_values(self):
        self.assertEqual([app_globals.EmailType.CONFIRM_EMAIL, app_globals.EmailType.CONFIRMED_EMAIL,
                          app_globals.EmailType.CANCELLED_EMAIL, app_globals.EmailType.UPDATED_EMAIL], [0, 1, 2, 3])


class TestReminderEmailType(unittest.TestCase):

    def test_the_reminder_type_is_new_and_unique(self):
        values = [getattr(app_globals.EmailType, n) for n in dir(app_globals.EmailType) if n.endswith('_EMAIL')]

        self.assertEqual(app_globals.EmailType.REMINDER_EMAIL, 4)
        self.assertEqual(len(values), len(set(values)))

    def test_the_default_keywords_include_the_unsubscribe_marker(self):
        self.assertEqual(app_globals.DEFAULT_KEYWORDS_PAGES['UNSUBSCRIBE_LINK'], '{unsubscribe_link}')

    def test_a_custom_keywords_setting_without_the_new_marker_still_renders(self):
        custom = {k: v for k, v in app_globals.KEYWORDS_PAGES.items() if k != 'UNSUBSCRIBE_LINK'}

        with mock.patch.object(ec, 'KEYWORDS_PAGES', custom):
            body, _ = render(LINK)

        self.assertIn('/baja/aaaa/TOK123"', body)

    def test_send_reminder_booking_mail_uses_the_reminder_page_and_type_and_forwards_the_link(self):
        with mock.patch.object(ec, 'send_mail_booking', return_value=True) as send:
            result = ec.send_reminder_booking_mail('local', 'booking', 'tok', LINK, _uuid='u')

        self.assertTrue(result)
        args, kwargs = send.call_args
        self.assertEqual(args, ('local', 'booking', 'tok', app_globals.EMAIL_REMINDER_PAGE, app_globals.EmailType.REMINDER_EMAIL))
        self.assertEqual((kwargs['unsubscribe_link'], kwargs['_uuid']), (LINK, 'u'))

    def test_send_mail_booking_renders_with_the_link_and_sends_the_rendered_body(self):
        local = SimpleNamespace(name='Salon', location='Europe/Madrid', local_settings=SimpleNamespace(), id='L')
        book = SimpleNamespace(client_email='ana@example.com')
        with mock.patch.object(ec, 'render_page', return_value=('<b>cuerpo</b>', 'Asunto')) as rendered, \
                mock.patch.object(ec, 'mail_local_sender', return_value=True) as sender:
            ok = ec.send_mail_booking(local, book, 'tok', 'pages/email_reminder.html', app_globals.EmailType.REMINDER_EMAIL,
                                      unsubscribe_link=LINK)

        self.assertTrue(ok)
        self.assertEqual(rendered.call_args.kwargs['unsubscribe_link'], LINK)
        self.assertEqual(sender.call_args.args[1:3], ('ana@example.com', 'Asunto'))

    def test_the_default_reminder_page_name(self):
        self.assertEqual(app_globals.DEFAULT_EMAIL_REMINDER_PAGE, 'email_reminder.html')
