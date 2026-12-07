"""`db/init.sql` (MariaDB de desarrollo, de CI y de estos tests) debe tener todas las tablas, columnas, índices y claves únicas que declaran los
modelos. Sin esto, una migración aplicada en producción a mano y olvidada en `init.sql` solo se descubre cuando falla un endpoint (así se vio
`session_token.datetime_expires` de la purga, #215)."""
import pytest

from tests.integration.services.config_integration import db_query

pytestmark = pytest.mark.services


@pytest.fixture(scope='module')
def metadata():
    from tests.integration.services.config_integration import build_app
    build_app()
    from db import db
    return db.metadata


def test_every_model_table_and_column_exists_in_the_real_schema(metadata):
    actual = {}
    for table, column in db_query('SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = DATABASE()'):
        actual.setdefault(table, set()).add(column)
    missing = [f'{t.name}.{c.name}' for t in metadata.sorted_tables for c in t.columns if c.name not in actual.get(t.name, set())]
    assert missing == [], f'En los modelos pero no en db/init.sql: {missing}'


def test_every_model_index_exists_in_the_real_schema(metadata):
    actual = {}
    for table, index in db_query('SELECT table_name, index_name FROM information_schema.statistics WHERE table_schema = DATABASE()'):
        actual.setdefault(table, set()).add(index)
    missing = [f'{t.name}.{i.name}' for t in metadata.sorted_tables for i in t.indexes if i.name and i.name not in actual.get(t.name, set())]
    assert missing == [], f'Índices de los modelos que faltan en db/init.sql: {missing}'
