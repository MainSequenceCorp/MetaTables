"""Bound, scoped inserts and reads of already registered tutorial tables."""

from uuid import UUID

from metatables import MetaTable, TimeIndexTableRef
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.compiled_sql.v1 import dialect_insert as insert

from .frames import START
from .tables import Asset, DailyReturn, MovingAverage, RollingVolatility

INSTRUMENTS = (
    {
        "uid": UUID("00000000-0000-4000-8000-000000000101"),
        "symbol": "SPY",
        "name": "SPDR S&P 500 ETF Trust",
    },
    {
        "uid": UUID("00000000-0000-4000-8000-000000000102"),
        "symbol": "QQQ",
        "name": "Invesco QQQ Trust",
    },
    {
        "uid": UUID("00000000-0000-4000-8000-000000000103"),
        "symbol": "IWM",
        "name": "iShares Russell 2000 ETF",
    },
)


def seed_operation(*, data_source_uid=None, dialect=None):
    # Without a DataSource or dialect, the statement is compiled for the selected API's.
    table = Asset.__table__
    statement = insert(table, dialect=dialect).values(list(INSTRUMENTS))
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.symbol],
        set_={"name": statement.excluded.name},
    ).returning(table.c.uid, table.c.symbol, table.c.name)
    return compile_sqlalchemy_statement(
        statement,
        operation="insert", dialect=dialect,
        data_source_uid=data_source_uid,
        limits={"max_rows": 3, "statement_timeout_ms": 15000},
    )


def seed_assets():
    result = MetaTable.execute_operation(seed_operation())
    rows = result.get("rows", [])
    if len(rows) != 3:
        raise RuntimeError("Expected three instrument rows from the seed operation.")
    return rows


def published(model) -> TimeIndexTableRef:
    """The catalog's table of a model, found by its namespace and name."""
    return TimeIndexTableRef.from_physical_identity(
        schema=model.__table__.schema, table_name=model.__table__.name)


def read_returns(symbol: str = "SPY"):
    return published(DailyReturn).get_df_between_dates(
        start_date=START,
        dimension_filters={"symbol": [symbol]},
        columns=["daily_return"],
    )


def read_volatility(symbol: str = "SPY"):
    return published(RollingVolatility).get_df_between_dates(
        start_date=START,
        dimension_filters={"symbol": [symbol]},
        columns=["annualized_volatility"],
    )


def read_average(symbol: str = "SPY"):
    return published(MovingAverage).get_df_between_dates(
        start_date=START,
        dimension_filters={"symbol": [symbol]},
        columns=["average_close"],
    )
