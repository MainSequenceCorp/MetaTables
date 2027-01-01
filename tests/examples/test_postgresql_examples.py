"""Execute guide SQLAlchemy, query, and producer assets in disposable PostgreSQL."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from metatables.examples.external_table import positions
from metatables.examples.query import account_query
from metatables.examples.tables import Account, Balance, Base
from metatables.examples.updater import BalanceConfig, sample_balances


def test_documented_tables_query_and_produced_rows_in_postgresql():
    url = os.environ.get('METATABLES_TEST_PHYSICAL_URL')
    if not url:
        pytest.skip('METATABLES_TEST_PHYSICAL_URL is not set')
    parsed = urlsplit(url)
    if parsed.hostname not in {'127.0.0.1', 'localhost'} or parsed.path != '/metatables_test_physical':
        pytest.fail('Example execution requires the disposable local physical database')
    engine = create_engine(make_url(url).set(drivername='postgresql+psycopg2'))
    tables = [Account.__table__, Balance.__table__, positions]
    # Never reuse or remove existing objects, even in an explicitly selected test DB.
    try:
        assert all(not inspect(engine).has_table(t.name, schema=t.schema) for t in tables)
        with engine.begin() as connection:
            connection.execute(CreateSchema('ledger'))  # the API creates a namespace's schema
            Base.metadata.create_all(connection, checkfirst=False)
            positions.create(connection, checkfirst=False)
            account_uid = uuid4()
            connection.execute(Account.__table__.insert(), {'uid': account_uid, 'name': "O'Reilly"})
            frame = sample_balances(BalanceConfig(account_uid=account_uid, start=datetime(2026, 1, 1, tzinfo=timezone.utc)))
            connection.execute(Balance.__table__.insert(), frame.reset_index().to_dict('records'))
            payload = account_query(str(uuid4()), "O'Reilly", dialect="postgresql")
            result = connection.exec_driver_sql(payload.statement.sql, payload.statement.parameters).mappings().all()
            assert len(result) == 1 and result[0]['name'] == "O'Reilly"
            assert connection.execute(select(Balance.balance).order_by(Balance.time_index)).scalars().all() == [100.0, 105.0, 103.0]
            assert inspect(connection).get_foreign_keys(Balance.__tablename__, schema='ledger')[0]['referred_table'] == Account.__tablename__
            positions.drop(connection)
            Base.metadata.drop_all(connection)
            connection.execute(DropSchema('ledger'))
    finally:
        engine.dispose()
