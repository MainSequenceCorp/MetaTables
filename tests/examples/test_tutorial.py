"""Exercise the tutorial's data, producers, and fixed migration without a hosted API."""

import os
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pandas as pd
import pytest
from alembic import command
from pandas.testing import assert_frame_equal
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from examples.tutorial.frames import START, daily_returns, recorded_prices
from examples.tutorial.migrations import migration
from examples.tutorial.operations import seed_operation
from examples.tutorial.tables import Asset, DailyClose, DailyReturn
from examples.tutorial.updaters import DailyReturns, RecordedPrices, ReturnConfig
from metatables import TimeIndexMetaTable, UpdateStatistics
from metatables.migrations import alembic_config_for_provider


def test_recorded_prices_and_returns_preserve_grain_and_per_symbol_values():
    prices = recorded_prices()
    returns = daily_returns(prices)
    assert len(prices) == 69
    assert len(returns) == 66
    for frame in (prices, returns):
        assert frame.index.names == ["time_index", "symbol"]
        assert str(frame.index.levels[0].dtype) == "datetime64[ns, UTC]"
        assert frame.index.is_unique
        assert frame.index.is_monotonic_increasing
    assert returns.groupby(level="symbol").size().to_dict() == {"IWM": 22, "QQQ": 22, "SPY": 22}
    first_spy = returns.xs("SPY", level="symbol").iloc[0, 0]
    assert first_spy == pytest.approx(748.401978 / 752.890381 - 1)
    for symbol in ("SPY", "QQQ", "IWM"):
        expected = prices.xs(symbol, level="symbol").adjusted_close.pct_change().dropna()
        pd.testing.assert_series_equal(
            returns.xs(symbol, level="symbol").daily_return,
            expected,
            check_names=False,
        )


def test_incremental_return_keeps_preceding_close_and_completed_sample_is_empty():
    prices = recorded_prices()
    full = daily_returns(prices)
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    incremental = daily_returns(prices, after=boundary)
    assert len(incremental) == 6
    assert_frame_equal(incremental, full.loc[full.index.get_level_values("time_index") > boundary])
    end = pd.Timestamp("2026-07-17", tz="UTC")
    assert recorded_prices(after=end).empty
    assert daily_returns(prices, after=end).empty
    assert daily_returns(pd.DataFrame()).empty
    assert len(recorded_prices(symbols=("SPY",))) == 23


def test_connected_updaters_use_explicit_storage_and_incremental_statistics(monkeypatch):
    # Bind isolated catalog responses locally; construction must not need transport.
    for model in (DailyClose, DailyReturn):
        uid = str(uuid4())
        metadata = TimeIndexMetaTable.model_construct(uid=uid)
        for attribute, value in {
            "__time_index_meta_table__": metadata,
            "__metatable__": metadata,
            "__metatable_uid__": uid,
            "__metatable_data_source_uid__": "tutorial-test-data-source",
        }.items():
            monkeypatch.setattr(model, attribute, value, raising=False)

    updater = DailyReturns(
        config=ReturnConfig(price_table=DailyClose), output_table=DailyReturn, hash_namespace="test"
    )
    prices = updater.dependencies()["prices"]
    assert isinstance(prices, RecordedPrices)
    assert updater.output_table is DailyReturn
    assert prices.output_table is DailyClose
    assert prices.hash_namespace == updater.hash_namespace == "test"
    repeated = DailyReturns(
        config=ReturnConfig(price_table=DailyClose), output_table=DailyReturn, hash_namespace="test"
    )
    assert repeated.update_hash == updater.update_hash
    subset = DailyReturns(
        config=ReturnConfig(price_table=DailyClose, symbols=("SPY",)),
        output_table=DailyReturn,
        hash_namespace="test",
    )
    assert subset.update_hash != updater.update_hash
    assert subset.prices.update_hash != prices.update_hash

    prices.update_statistics = UpdateStatistics()
    assert_frame_equal(prices.update(), recorded_prices())
    prices.update_statistics = UpdateStatistics(
        max_time_index_value=pd.Timestamp("2026-07-17", tz="UTC")
    )
    assert prices.update().empty
    reads = []

    def stored_prices(**kwargs):
        reads.append(kwargs)
        return recorded_prices()

    monkeypatch.setattr(prices, "get_df_between_dates", stored_prices)
    updater.update_statistics = UpdateStatistics()
    assert_frame_equal(updater.update(), daily_returns(recorded_prices()))
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    updater.update_statistics = UpdateStatistics(max_time_index_value=boundary)
    assert_frame_equal(updater.update(), daily_returns(recorded_prices(), after=boundary))
    assert all(read["start_date"] == START for read in reads)
    assert all(read["dimension_filters"] == {"symbol": ["SPY", "QQQ", "IWM"]} for read in reads)


def test_fixed_migration_upgrades_matches_contracts_and_downgrades_on_sqlite(tmp_path):
    url = f"sqlite+pysqlite:///{tmp_path / 'tutorial.sqlite'}"
    config = alembic_config_for_provider(migration, sqlalchemy_url=url)
    config.set_main_option("sqlalchemy.echo", "false")
    assert set(migration.metatable_models) == {Asset, DailyClose, DailyReturn}
    command.upgrade(config, "head")
    engine = create_engine(url)
    try:
        assert set(inspect(engine).get_table_names()) == {
            Asset.__tablename__,
            DailyClose.__tablename__,
            DailyReturn.__tablename__,
            migration.version_table,
        }
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(f'SELECT version_num FROM "{migration.version_table}"')
                ).scalar_one()
                == "0001"
            )
        command.check(config)
        command.downgrade(config, "base")
        assert inspect(engine).get_table_names() == [migration.version_table]
    finally:
        engine.dispose()


def test_tutorial_migration_seed_and_observations_in_postgresql():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.path != "/metatables_test_physical"
    ):
        pytest.fail("Tutorial execution requires the disposable local physical database")
    engine = create_engine(make_url(url).set(drivername="postgresql+psycopg2"))
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            names = [
                Asset.__tablename__,
                DailyClose.__tablename__,
                DailyReturn.__tablename__,
                migration.version_table,
            ]
            assert all(not inspect(connection).has_table(name) for name in names)
            config = alembic_config_for_provider(migration, sqlalchemy_url=url)
            config.attributes["connection"] = connection
            config.set_main_option("sqlalchemy.echo", "false")
            command.upgrade(config, "head")
            command.check(config)

            resource = SimpleNamespace(
                uid=str(uuid4()), data_source_uid=str(uuid4()), physical_schema=None, physical_table_name=Asset.__tablename__
            )
            operation = seed_operation(resource, dialect="postgresql")
            for _ in range(2):
                rows = (
                    connection.exec_driver_sql(
                        operation.statement.sql, operation.statement.parameters
                    )
                    .mappings()
                    .all()
                )
                assert {row["symbol"] for row in rows} == {"SPY", "QQQ", "IWM"}
            assert (
                connection.execute(select(func.count()).select_from(Asset.__table__)).scalar_one()
                == 3
            )

            prices = recorded_prices()
            returns = daily_returns(prices)
            connection.execute(
                DailyClose.__table__.insert(), prices.reset_index().to_dict("records")
            )
            connection.execute(
                DailyReturn.__table__.insert(), returns.reset_index().to_dict("records")
            )
            assert (
                connection.execute(
                    select(func.count()).select_from(DailyClose.__table__)
                ).scalar_one()
                == 69
            )
            assert (
                connection.execute(
                    select(func.count()).select_from(DailyReturn.__table__)
                ).scalar_one()
                == 66
            )
            stored = (
                connection.execute(
                    select(DailyReturn.daily_return)
                    .where(DailyReturn.symbol == "SPY")
                    .order_by(DailyReturn.time_index)
                )
                .scalars()
                .all()
            )
            assert stored == pytest.approx(returns.xs("SPY", level="symbol").daily_return.to_list())
            for model, values in (
                (DailyClose, {"time_index": START, "symbol": "SPY", "adjusted_close": 1.0}),
                (DailyReturn, {"time_index": START, "symbol": "UNKNOWN", "daily_return": 0.01}),
            ):
                with pytest.raises(IntegrityError), connection.begin_nested():
                    connection.execute(model.__table__.insert(), values)
            transaction.rollback()
    finally:
        engine.dispose()
