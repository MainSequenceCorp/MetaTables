"""SQL transport values and client-side UUID-default convenience."""
from decimal import Decimal

import sqlalchemy as sa

from metatables.api.backend.backends.restricted_sql import json_value
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement


def test_sql_json_sanitizer_handles_nonfinite_decimal():
    assert json_value({'nan': Decimal('NaN'), 'value': Decimal('1.25')}) == {'nan': None, 'value': 1.25}


def test_client_insert_null_uuid_uses_default_without_server_rewrite():
    table = sa.Table('items', sa.MetaData(), sa.Column('uid', sa.Uuid(), primary_key=True), sa.Column('value', sa.Integer))
    payload = compile_sqlalchemy_statement(table.insert().values(uid=None, value=1), operation='insert',
        data_source_uid='f936ff9d-d979-4318-83c3-dc0a56b3e6f1', dialect='postgresql')
    assert 'DEFAULT' in payload.statement.sql
    assert 'scope' not in payload.model_dump()
