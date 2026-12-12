"""El catálogo de eventos (helpers/LogEvents.py) y el código no pueden divergir (#216)."""
import os
import re
import unittest

from helpers.LogEvents import EVENTS

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKIP_DIRS = {'.venv', 'tests', 'private', 'public', '__pycache__', '.git', 'migrations', 'benchmark', 'mcp_servers', 'scripts'}
EVENT_RE = re.compile(r"""\bevent\s*=\s*['"]([a-z_]+\.[a-z_]+)['"]""")
NAME_RE = re.compile(r"""['"]([a-z_]+\.[a-z_]+)['"]""")
NAME_FORMAT = re.compile(r'^[a-z_]+\.[a-z_]+$')


def _source_files():
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')]
        for name in files:
            if name.endswith('.py') and name != 'LogEvents.py':
                yield os.path.join(folder, name)


class TestEventCatalog(unittest.TestCase):

    def setUp(self):
        self.emitted, self.mentioned = {}, set()
        for path in _source_files():
            with open(path, encoding='utf-8') as f:
                text = f.read()
            for name in EVENT_RE.findall(text):
                self.emitted.setdefault(name, path)
            self.mentioned.update(NAME_RE.findall(text))

    def test_every_event_emitted_by_the_code_is_in_the_catalog(self):
        unknown = {n: os.path.relpath(p, ROOT) for n, p in self.emitted.items() if n not in EVENTS}
        self.assertEqual(unknown, {}, 'Añade estos eventos a helpers/LogEvents.py y a docs/logging.md')

    def test_every_catalog_event_still_exists_in_the_code(self):
        orphans = sorted(n for n in EVENTS if n not in self.mentioned and n != 'app.message')
        self.assertEqual(orphans, [], 'Eventos catalogados que ya no emite nada: bórralos de helpers/LogEvents.py')

    def test_names_follow_the_domain_action_format_and_have_a_description(self):
        for name, description in EVENTS.items():
            self.assertRegex(name, NAME_FORMAT)
            self.assertGreater(len(description), 10, name)

    def test_the_documentation_lists_every_event(self):
        with open(os.path.join(ROOT, 'docs', 'logging.md'), encoding='utf-8') as f:
            docs = f.read()
        missing = [n for n in EVENTS if f'`{n}`' not in docs]
        self.assertEqual(missing, [], 'Falta documentar estos eventos en docs/logging.md')


if __name__ == '__main__':
    unittest.main()
