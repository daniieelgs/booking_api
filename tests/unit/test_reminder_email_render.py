"""Correo de recordatorio (F1.7): tipo, marcadores, enlace de baja con token y bloque opcional, y que el resto de correos no cambia.
Sin BD: la plantilla se inyecta en lugar de leerla de los ficheros públicos del local."""
import datetime
import re
import unittest
from pathlib import Path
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

LOCAL = SimpleNamespace(id='L' * 32, name='Salon Test', address='Calle Falsa 1', location='Europe/Madrid')
SETTINGS = SimpleNamespace(
    confirmation_link='https://example.com/confirm/{booking_token}', cancel_link='https://example.com/cancel/{booking_token}',
    update_link='https://example.com/update/{booking_token}', maps='https://maps.example.com/x', phone_contact='600000000',
    email_contact='info@example.com', booking_timeout=None, website='https://example.com', whatsapp='https://wa.example.com')
BOOKING = SimpleNamespace(client_name='Ana', datetime_init=datetime.datetime(2030, 6, 2, 12, 0), comment='',
                          services=[SimpleNamespace(name='Corte')], total_price=15.0,
                          worker=SimpleNamespace(name='Luis', last_name='P'), uuid_log='u-1')
LINK = 'https://example.com/baja/aaaa/{booking_token}'


def render(link='', template=TEMPLATE, token='TOK123', settings=SETTINGS):
    response = SimpleNamespace(get_data=lambda: template.encode('utf-8'))
    with mock.patch.object(ec, 'generateFileResponse', return_value=response):
        return ec.render_page(LOCAL, settings, BOOKING, token, 'pages/email_reminder.html', unsubscribe_link=link)


def with_settings(**changes):
    return SimpleNamespace(**{**vars(SETTINGS), **changes})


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


OPTIONAL_UPDATE = """<html><head><title>T</title></head><body>
<a href="{cancel_link}">Cancelar</a>
<!-- UPDATE:START -->
<a class="cambiar" href="{update_link}">Cambiar</a>
<!-- UPDATE:END -->
</body></html>"""


class TestOptionalUpdateBlock(unittest.TestCase):

    def test_the_update_button_is_kept_with_the_update_url_and_the_token(self):
        body, _ = render(template=OPTIONAL_UPDATE)

        self.assertIn('<a class="cambiar" href="https://example.com/update/TOK123">', body)
        self.assertIn('href="https://example.com/cancel/TOK123"', body)

    def test_the_update_url_is_not_the_cancel_url(self):
        body, _ = render(template=OPTIONAL_UPDATE)

        self.assertEqual(body.count('https://example.com/cancel/'), 1)
        self.assertEqual(body.count('https://example.com/update/'), 1)

    def test_without_an_update_link_the_whole_block_disappears_and_cancel_stays(self):
        for value in (None, ''):
            body, _ = render(template=OPTIONAL_UPDATE, settings=with_settings(update_link=value))

            self.assertNotIn('cambiar', body)
            self.assertNotIn('UPDATE:', body)
            self.assertNotIn('href=""', body)
            self.assertIn('href="https://example.com/cancel/TOK123"', body)

    def test_a_page_without_the_block_is_untouched_by_an_empty_update_link(self):
        body, _ = render(template=TEMPLATE, settings=with_settings(update_link=None))

        self.assertIn('Cancelar', body)  # sin bloque no se quita nada (el aviso del log lo cubre la clase siguiente)


class TestEmptyLinkWarning(unittest.TestCase):

    def render_logging(self, **kwargs):
        with mock.patch.object(ec, 'log') as log:
            result = render(**kwargs)
        return result, [c for c in log.call_args_list if c.kwargs.get('level') == 'WARNING']

    def test_a_visible_link_whose_setting_is_empty_is_reported_with_its_name_and_still_renders(self):
        result, warnings = self.render_logging(template=TEMPLATE, settings=with_settings(update_link=None), link=LINK)

        self.assertIsNot(result, False)
        self.assertEqual(len(warnings), 1)
        self.assertIn("'update_link'", warnings[0].args[0])
        self.assertIn('{update_link}', warnings[0].args[0])

    def test_one_warning_per_empty_link(self):
        _, warnings = self.render_logging(template=TEMPLATE, settings=with_settings(update_link=None, cancel_link=None), link=LINK)

        self.assertEqual(sorted(w.args[0].split("setting '")[1].split("'")[0] for w in warnings), ['cancel_link', 'update_link'])

    def test_a_marker_inside_an_html_comment_is_not_visible_so_it_is_not_reported(self):
        disabled = TEMPLATE.replace('<a href="{update_link}">Cambiar</a>', '<!-- <a href="{update_link}">Cambiar</a> -->')

        _, warnings = self.render_logging(template=disabled, settings=with_settings(update_link=None), link=LINK)

        self.assertEqual(warnings, [])

    def test_a_removed_optional_block_is_not_reported(self):
        _, warnings = self.render_logging(template=OPTIONAL_UPDATE, settings=with_settings(update_link=None))
        self.assertEqual(warnings, [])

        _, warnings = self.render_logging(template=TEMPLATE, link='')  # el bloque de baja se quita solo
        self.assertEqual(warnings, [])

    def test_a_fully_configured_local_produces_no_warning(self):
        _, warnings = self.render_logging(template=TEMPLATE, link=LINK)

        self.assertEqual(warnings, [])


EXAMPLE = Path(__file__).resolve().parents[2] / 'docs' / 'templates' / 'email_reminder.example.html'


class TestExampleTemplate(unittest.TestCase):
    """La plantilla de ejemplo versionada se renderiza de verdad: es lo que el dueño copia y sube a cada servidor."""

    @staticmethod
    def example():
        return EXAMPLE.read_text(encoding='utf-8')

    def test_every_marker_is_replaced_and_the_subject_comes_from_the_title(self):
        body, subject = render(LINK, template=self.example())

        self.assertEqual(re.findall(r'\{[a-z_\-]+\}', body), [])
        self.assertEqual(subject, 'Recordatorio de tu cita en Salon Test')
        self.assertIn('Hola Ana', body)
        self.assertIn('02/06/2030', body)

    def test_the_links_carry_the_token_and_the_cancel_url_is_not_the_update_url(self):
        body, _ = render(LINK, template=self.example())

        self.assertIn('href="https://example.com/cancel/TOK123"', body)
        self.assertIn('href="https://example.com/update/TOK123"', body)
        self.assertIn('href="https://example.com/baja/aaaa/TOK123"', body)
        self.assertEqual(body.count('https://example.com/cancel/'), 1)

    def test_without_update_and_unsubscribe_links_both_blocks_go_and_no_link_is_empty(self):
        body, _ = render('', template=self.example(), settings=with_settings(update_link=None))

        self.assertNotIn('Ver o modificar', body)
        self.assertNotIn('No quiero recibir', body)
        self.assertNotIn('href=""', body)
        self.assertIn('Cancelar reserva', body)
        self.assertEqual(re.findall(r'\{[a-z_\-]+\}', body), [])

    def test_the_example_has_no_real_data(self):
        text = self.example().lower()

        for forbidden in ('sublime', 'sublimebarberia', '@gmail', 'icons8', 'http://', 'https://'):
            self.assertNotIn(forbidden, text)

    def test_the_optional_blocks_are_declared_once_each(self):
        text = self.example()

        for name in ('UPDATE', 'UNSUBSCRIBE'):
            self.assertEqual((text.count('%s:START' % name), text.count('%s:END' % name)), (1, 1))
