"""Regresión: `privacy_request.admin_token_id` guarda `session_token.id`, que es CHAR(32), no un entero."""
import os
import re

from models.privacy_request import PrivacyRequestModel
from models.session_token import SessionTokenModel

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as f:
        return f.read()


def test_model_column_matches_session_token_id():
    col = PrivacyRequestModel.__table__.c.admin_token_id
    ref = SessionTokenModel.__table__.c.id
    assert type(col.type) is type(ref.type)
    assert col.type.length == ref.type.length == 32


def test_sql_files_declare_char32():
    for parts in (('db', 'init.sql'), ('docs', 'migrations', 'privacy-M1-requests.sql')):
        sql = _read(*parts)
        assert re.search(r'admin_token_id CHAR\(32\) NULL', sql), parts
        assert 'admin_token_id INT' not in sql, parts
    assert 'MODIFY admin_token_id CHAR(32)' in _read('docs', 'migrations', 'privacy-M1-requests.sql')
