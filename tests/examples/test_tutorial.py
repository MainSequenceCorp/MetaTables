"""Exercise the tutorial's data, producers, and fixed migration without a hosted API."""

import os
from urllib.parse import urlsplit
from uuid import uuid4

import pandas as pd
import pytest
from alembic import command
from pandas.testing import assert_frame_equal
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema

from metatables import TimeIndexMetaTable, UpdateStatistics
from metatables.compiled_sql.sqlite import DRIVER
from metatables.examples.tutorial.frames import (
    START,
    SYMBOLS,
    daily_returns,
    moving_average,
    recorded_prices,
    rolling_volatility,
)
from metatables.examples.tutorial.migrations import migration
from metatables.examples.tutorial.operations import seed_operation
from metatables.examples.tutorial.tables import NAMESPACE, Asset, DailyClose, DailyReturn
from metatables.examples.tutorial.tables import MovingAverage as AverageTable
from metatables.examples.tutorial.tables import RollingVolatility as VolatilityTable
from metatables.examples.tutorial.updaters import (
    AverageConfig,
    DailyReturns,
    MovingAverage,
    PriceConfig,
    RecordedPrices,
    ReturnConfig,
    RollingVolatility,
    VolatilityConfig,
    build_pipeline,
)
from metatables.migrations import alembic_config_for_provider


def progress(at, symbols=SYMBOLS):
    """Statistics as the API stores them once each symbol has rows through ``at``."""
    return UpdateStatistics(global_index_progress={"max": at}, index_progress=dict.fromkeys(symbols, at))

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


@pytest.fixture
def bound_tutorial_tables(monkeypatch):
    # Bind isolated catalog responses locally; construction must not need transport.
    for model in (DailyClose, DailyReturn, VolatilityTable, AverageTable):
        uid = str(uuid4())
        metadata = TimeIndexMetaTable.model_construct(uid=uid)
        for attribute, value in {
            "__time_index_meta_table__": metadata,
            "__metatable__": metadata,
            "__metatable_uid__": uid,
            "__metatable_data_source_uid__": "tutorial-test-data-source",
        }.items():
            monkeypatch.setattr(model, attribute, value, raising=False)


def test_connected_updaters_use_explicit_storage_and_incremental_statistics(
    monkeypatch, bound_tutorial_tables
):
    monkeypatch.setattr("metatables.examples.tutorial.updaters.random", lambda: 0.75)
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
    prices.update_statistics = progress(pd.Timestamp("2026-07-17", tz="UTC"))
    assert prices.update().empty
    reads = []

    def stored_prices(**kwargs):
        reads.append(kwargs)
        return recorded_prices()

    monkeypatch.setattr(prices, "get_df_between_dates", stored_prices)
    updater.update_statistics = UpdateStatistics()
    assert_frame_equal(updater.update(), daily_returns(recorded_prices()))
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    updater.update_statistics = progress(boundary)
    assert_frame_equal(updater.update(), daily_returns(recorded_prices(), after=boundary))
    assert all(read["start_date"] == START for read in reads)
    assert all(read["dimension_filters"] == {"symbol": ["SPY", "QQQ", "IWM"]} for read in reads)


def test_volatility_has_full_windows_per_symbol_and_retains_incremental_history():
    returns = daily_returns(recorded_prices())
    volatility = rolling_volatility(returns)
    assert len(volatility) == 54
    assert volatility.groupby(level="symbol").size().to_dict() == {"IWM": 18, "QQQ": 18, "SPY": 18}
    assert volatility.index.names == ["time_index", "symbol"]
    assert str(volatility.index.levels[0].dtype) == "datetime64[ns, UTC]"
    assert volatility.index.is_unique and volatility.index.is_monotonic_increasing
    for symbol in ("SPY", "QQQ", "IWM"):
        values = returns.xs(symbol, level="symbol").daily_return
        expected = values.rolling(5, min_periods=5).std(ddof=1).dropna() * 252 ** 0.5
        pd.testing.assert_series_equal(
            volatility.xs(symbol, level="symbol").annualized_volatility,
            expected,
            check_names=False,
        )
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    assert_frame_equal(
        rolling_volatility(returns, after=boundary),
        volatility.loc[volatility.index.get_level_values("time_index") > boundary],
    )
    empty = rolling_volatility(returns, after=pd.Timestamp("2026-07-17", tz="UTC"))
    assert empty.empty
    assert str(empty.index.levels[0].dtype) == "datetime64[ns, UTC]"
    assert rolling_volatility(returns.iloc[:0]).empty
    assert rolling_volatility(returns, window_sessions=30).empty
    with pytest.raises(ValueError, match="at least two"):
        rolling_volatility(returns, window_sessions=1)


def test_roots_share_the_same_return_producer_and_volatility_reads_its_output(
    monkeypatch, bound_tutorial_tables
):
    returns_root = build_pipeline("returns")
    volatility_root = build_pipeline("volatility")
    assert isinstance(volatility_root, RollingVolatility)
    assert volatility_root.output_table is VolatilityTable
    dependent_returns = volatility_root.dependencies()["returns"]
    assert dependent_returns.update_hash == returns_root.update_hash
    assert dependent_returns.output_table is returns_root.output_table is DailyReturn
    assert dependent_returns.prices.update_hash == returns_root.prices.update_hash
    assert volatility_root.hash_namespace == dependent_returns.hash_namespace == "market-tutorial"
    different_window = RollingVolatility(
        config=VolatilityConfig(price_table=DailyClose, return_table=DailyReturn, window_sessions=10),
        output_table=VolatilityTable,
        hash_namespace="market-tutorial",
    )
    assert different_window.update_hash != volatility_root.update_hash
    assert different_window.returns.update_hash == dependent_returns.update_hash
    reads = []
    returns = daily_returns(recorded_prices())

    def stored_returns(**kwargs):
        reads.append(kwargs)
        return returns

    monkeypatch.setattr(dependent_returns, "get_df_between_dates", stored_returns)
    volatility_root.update_statistics = UpdateStatistics()
    assert_frame_equal(volatility_root.update(), rolling_volatility(returns))
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    volatility_root.update_statistics = progress(boundary)
    assert_frame_equal(volatility_root.update(), rolling_volatility(returns, after=boundary))
    assert all(read == {"start_date": START, "dimension_filters": {"symbol": ["SPY", "QQQ", "IWM"]}} for read in reads)



def test_moving_average_has_full_windows_per_symbol_and_retains_incremental_history():
    prices = recorded_prices()
    average = moving_average(prices)
    assert len(average) == 57 and average.index.names == ["time_index", "symbol"]
    assert average.groupby("symbol").size().to_dict() == {"IWM": 19, "QQQ": 19, "SPY": 19}
    spy = prices.xs("SPY", level="symbol")["adjusted_close"]
    assert average.xs("SPY", level="symbol")["average_close"].iloc[0] == pytest.approx(spy.iloc[:5].mean())
    boundary = pd.Timestamp("2026-07-15", tz="UTC")
    assert_frame_equal(moving_average(prices, after=boundary), average.loc[average.index.get_level_values(0) > boundary])
    assert moving_average(prices.iloc[:0]).empty and moving_average(prices, window_sessions=30).empty
    with pytest.raises(ValueError, match="at least two"):
        moving_average(prices, window_sessions=1)


def test_average_and_volatility_write_different_tables_and_share_the_price_producer(
    monkeypatch, bound_tutorial_tables
):
    volatility, average = build_pipeline("volatility"), build_pipeline("average")
    assert isinstance(average, MovingAverage) and average.output_table is AverageTable
    assert volatility.output_table is VolatilityTable
    # The average reads the prices directly; the volatility reaches them through the returns.
    assert set(average.dependencies()) == {"prices"}
    assert average.prices.update_hash == volatility.returns.prices.update_hash
    assert average.prices.output_table is DailyClose
    different_window = MovingAverage(
        config=AverageConfig(price_table=DailyClose, window_sessions=10),
        output_table=AverageTable, hash_namespace="market-tutorial",
    )
    assert different_window.update_hash != average.update_hash
    monkeypatch.setattr(average.prices, "get_df_between_dates", lambda **kwargs: recorded_prices())
    average.update_statistics = UpdateStatistics()
    assert_frame_equal(average.update(), moving_average(recorded_prices()))


def test_producers_sharing_a_table_start_from_their_own_symbols(bound_tutorial_tables):
    # A SPY-only producer has written DailyClose through the sample's last session.
    stats = progress(pd.Timestamp("2026-07-17", tz="UTC"), symbols=("SPY",))
    qqq = RecordedPrices(
        config=PriceConfig(symbols=("QQQ",)), output_table=DailyClose, hash_namespace="test"
    )
    qqq.update_statistics = stats
    assert_frame_equal(qqq.update(), recorded_prices(symbols=("QQQ",)))
    # Together they start at the earlier symbol; the runner's per-key filter drops SPY's rows.
    both = RecordedPrices(
        config=PriceConfig(symbols=("SPY", "QQQ")), output_table=DailyClose, hash_namespace="test"
    )
    both.update_statistics = stats
    assert_frame_equal(
        stats.filter_df_by_latest_value(both.update()), recorded_prices(symbols=("QQQ",))
    )

@pytest.mark.parametrize("draw, fails", [(0.0, True), (0.499, True), (0.5, False), (0.999, False)])
def test_returns_failure_draw_happens_once_even_when_sample_is_complete(
    monkeypatch, bound_tutorial_tables, draw, fails
):
    updater = build_pipeline("returns")
    updater.update_statistics = progress(pd.Timestamp("2026-07-17", tz="UTC"))
    draws = []
    reads = []

    def choose():
        draws.append(draw)
        return draw

    def stored_prices(**kwargs):
        reads.append(kwargs)
        return recorded_prices()

    monkeypatch.setattr("metatables.examples.tutorial.updaters.random", choose)
    monkeypatch.setattr(updater.prices, "get_df_between_dates", stored_prices)
    if fails:
        with pytest.raises(RuntimeError, match="Simulated DailyReturns failure"):
            updater.update()
        assert not reads
    else:
        assert updater.update().empty
        assert len(reads) == 1
    assert draws == [draw]


def test_fixed_migration_upgrades_matches_contracts_and_downgrades_on_sqlite(tmp_path):
    url = f"sqlite+pysqlite:///{tmp_path / 'tutorial.sqlite'}"
    config = alembic_config_for_provider(migration, sqlalchemy_url=url)
    config.set_main_option("sqlalchemy.echo", "false")
    assert set(migration.metatable_models) == {Asset, DailyClose, DailyReturn, VolatilityTable, AverageTable}
    command.upgrade(config, "head")
    engine = create_engine(url)
    try:
        assert set(inspect(engine).get_table_names()) == {f"{NAMESPACE}__{name}" for name in (
            "asset", "daily_close", "daily_return", "rolling_volatility", "moving_average", "alembic_version")}
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(f'SELECT version_num FROM "{NAMESPACE}__alembic_version"')
                ).scalar_one()
                == "0003"
            )
        command.check(config)
        command.downgrade(config, "base")
        assert inspect(engine).get_table_names() == [f"{NAMESPACE}__alembic_version"]
    finally:
        engine.dispose()


def test_new_revision_preserves_existing_tutorial_observations(tmp_path):
    url = f"sqlite+pysqlite:///{tmp_path / 'existing-tutorial.sqlite'}"
    config = alembic_config_for_provider(migration, sqlalchemy_url=url)
    config.set_main_option("sqlalchemy.echo", "false")
    command.upgrade(config, "0001")
    engine = create_engine(make_url(url).set(drivername=DRIVER))  # names tables as MetaTables does
    try:
        with engine.begin() as connection:
            connection.execute(Asset.__table__.insert(), {
                "uid": uuid4(), "symbol": "SPY", "name": "Existing instrument",
            })
            connection.execute(DailyClose.__table__.insert(), {
                "time_index": START, "symbol": "SPY", "adjusted_close": 123.0,
            })
            connection.execute(DailyReturn.__table__.insert(), {
                "time_index": START, "symbol": "SPY", "daily_return": 0.01,
            })
        for _ in range(2):
            command.upgrade(config, "head")
            with engine.connect() as connection:
                assert connection.execute(select(Asset.name)).scalar_one() == "Existing instrument"
                assert connection.execute(select(DailyClose.adjusted_close)).scalar_one() == 123.0
                assert connection.execute(select(DailyReturn.daily_return)).scalar_one() == 0.01
                assert connection.execute(select(func.count()).select_from(VolatilityTable.__table__)).scalar_one() == 0
                assert connection.execute(select(func.count()).select_from(AverageTable.__table__)).scalar_one() == 0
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
                VolatilityTable.__tablename__,
                migration.version_table,
            ]
            assert all(not inspect(connection).has_table(name, schema=NAMESPACE) for name in names)
            connection.execute(CreateSchema(NAMESPACE))  # the API creates a namespace's schema
            config = alembic_config_for_provider(migration, sqlalchemy_url=url)
            config.attributes["connection"] = connection
            config.set_main_option("sqlalchemy.echo", "false")
            command.upgrade(config, "head")
            command.check(config)

            operation = seed_operation(data_source_uid=str(uuid4()), dialect="postgresql")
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
