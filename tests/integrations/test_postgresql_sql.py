"""SQL statement classification and real isolated physical execution."""
from decimal import Decimal

import pytest

from api.backend.integrations.postgresql_sql import (
    SQLExecutionError,
    _json_value,
    _parse_single_statement,
    _statement_type,
)


@pytest.mark.parametrize('statement', [
    "SELECT ';'", 'SELECT $$a;b$$', '/* comment ; */ SELECT 1',
    'WITH sample AS (SELECT 1) SELECT * FROM sample',
])
def test_single_statement_accepts_quoted_separators_and_ctes(statement):
    assert _statement_type(_parse_single_statement(statement)) == 'select'

@pytest.mark.parametrize('statement', ['SELECT 1; DELETE FROM x', 'SELECT 1; /*comment*/ DROP TABLE x',
                                         "INSERT INTO x VALUES (';'); SELECT 2"])
def test_statement_parser_rejects_multiple_statements(statement):
    with pytest.raises(SQLExecutionError, match='exactly one'):
        _parse_single_statement(statement)

def test_sql_json_sanitizer_handles_nonfinite_decimal():
    assert _json_value({'nan': Decimal('NaN'), 'value': Decimal('1.25')}) == {'nan': None, 'value': 1.25}


def test_insert_null_generated_uuid_uses_postgresql_default():
    from types import SimpleNamespace

    from api.backend.integrations.postgresql_sql import _normalize_server_generated_uuid_pk_defaults
    table = SimpleNamespace(physical_table_name='items', management_mode='platform_managed',
        table_contract={'columns': [{'name': 'uid', 'data_type': 'uuid', 'primary_key': True}]})
    normalized = _normalize_server_generated_uuid_pk_defaults(
        sql_text='INSERT INTO "items" (uid, value) VALUES (%(id)s::UUID, %(value)s) RETURNING uid',
        parameters={'id': None, 'value': 1}, scoped_tables=[table])
    assert 'VALUES (DEFAULT, %(value)s)' in normalized
