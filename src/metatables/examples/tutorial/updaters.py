"""Four connected producers; the library owns dependency execution and run states.

Volatility and the moving average write different tables and both need the prices.
``run_together`` runs the two as one invocation, so the prices update once.
"""

import json
from datetime import datetime
from random import random
from typing import ClassVar, Literal

from pydantic import Field

from metatables import (
    PlatformTimeIndexMetaTable,
    TimeIndexTableUpdateConfig,
    TimeIndexTableUpdater,
    UpdatersFailedError,
    run_updaters,
)

from .frames import (
    AVERAGE_WINDOW,
    FIXTURE_NAME,
    START,
    SYMBOLS,
    VOLATILITY_WINDOW,
    daily_returns,
    moving_average,
    recorded_prices,
    rolling_volatility,
)
from .tables import DailyClose, DailyReturn
from .tables import MovingAverage as AverageTable
from .tables import RollingVolatility as VolatilityTable


class PriceConfig(TimeIndexTableUpdateConfig):
    symbols: tuple[Literal["SPY", "QQQ", "IWM"], ...] = Field(
        default=SYMBOLS,
        min_length=1,
        description="Recorded instruments included in this producer's scope.",
        examples=[["SPY", "QQQ", "IWM"]],
    )
    offset_start: datetime = Field(
        default=START,
        description="First recorded UTC trading day included in the backfill.",
        examples=["2026-06-15T00:00:00Z"],
    )
    fixture: Literal[FIXTURE_NAME] = Field(
        default=FIXTURE_NAME,
        description="Immutable sample version included in producer identity.",
    )


def own_progress(update_statistics, symbols) -> datetime | None:
    """Return the time every one of these symbols has reached, or None while one has no row.

    An output table can hold other producers' symbols, so its newest row is not this
    producer's progress. The runner drops the rows a symbol already has.
    """
    progress = [update_statistics.get_last_update_for_identity(symbol) for symbol in symbols]
    return None if any(value is None for value in progress) else min(progress)


class RecordedPrices(TimeIndexTableUpdater):
    def dependencies(self):
        return {}

    def update(self):
        return recorded_prices(
            symbols=self.config.symbols,
            start=self.config.offset_start,
            after=own_progress(self.update_statistics, self.config.symbols),
        )


class ReturnConfig(PriceConfig):
    price_table: type[PlatformTimeIndexMetaTable] = Field(
        description="Migrated price table consumed by this producer.",
    )


class DailyReturns(TimeIndexTableUpdater):
    FAILURE_PROBABILITY: ClassVar[float] = 0.5

    def __init__(
        self,
        config: ReturnConfig,
        output_table: type[PlatformTimeIndexMetaTable],
        *,
        hash_namespace: str | None = None,
    ):
        self.prices = RecordedPrices(
            config=PriceConfig(
                symbols=config.symbols,
                offset_start=config.offset_start,
                fixture=config.fixture,
            ),
            output_table=config.price_table,
            hash_namespace=hash_namespace,
        )
        super().__init__(config=config, output_table=output_table, hash_namespace=hash_namespace)

    def dependencies(self):
        return {"prices": self.prices}

    def update(self):
        # Execution behavior only: this draw does not change producer or data identity.
        if random() < self.FAILURE_PROBABILITY:
            raise RuntimeError("Simulated DailyReturns failure (50% probability per attempt).")
        # This finite sample is small; retain history so the next return has its prior close.
        prices = self.prices.get_df_between_dates(
            start_date=self.config.offset_start,
            dimension_filters={"symbol": list(self.config.symbols)},
        )
        return daily_returns(
            prices,
            after=own_progress(self.update_statistics, self.config.symbols),
        )


class VolatilityConfig(ReturnConfig):
    return_table: type[PlatformTimeIndexMetaTable] = Field(
        description="Migrated return table consumed by this producer.",
    )
    window_sessions: int = Field(
        default=VOLATILITY_WINDOW,
        ge=2,
        description="Number of trading-session returns in each rolling volatility window.",
        examples=[5],
    )


class RollingVolatility(TimeIndexTableUpdater):
    def __init__(
        self,
        config: VolatilityConfig,
        output_table: type[PlatformTimeIndexMetaTable],
        *,
        hash_namespace: str | None = None,
    ):
        self.returns = DailyReturns(
            config=ReturnConfig(
                price_table=config.price_table,
                symbols=config.symbols,
                offset_start=config.offset_start,
                fixture=config.fixture,
            ),
            output_table=config.return_table,
            hash_namespace=hash_namespace,
        )
        super().__init__(config=config, output_table=output_table, hash_namespace=hash_namespace)

    def dependencies(self):
        return {"returns": self.returns}

    def update(self):
        # Read the preceding sessions too so incremental results retain a full window.
        returns = self.returns.get_df_between_dates(
            start_date=self.config.offset_start,
            dimension_filters={"symbol": list(self.config.symbols)},
        )
        return rolling_volatility(
            returns,
            window_sessions=self.config.window_sessions,
            after=own_progress(self.update_statistics, self.config.symbols),
        )


class AverageConfig(ReturnConfig):
    window_sessions: int = Field(
        default=AVERAGE_WINDOW,
        ge=2,
        description="Number of trading-session closes in each moving-average window.",
        examples=[5],
    )


class MovingAverage(TimeIndexTableUpdater):
    """Reads the prices directly: it does not need the returns."""

    def __init__(
        self,
        config: AverageConfig,
        output_table: type[PlatformTimeIndexMetaTable],
        *,
        hash_namespace: str | None = None,
    ):
        # The same configuration as the price producer under DailyReturns, so both
        # declare one producer: the library identifies it by its update hash.
        self.prices = RecordedPrices(
            config=PriceConfig(
                symbols=config.symbols,
                offset_start=config.offset_start,
                fixture=config.fixture,
            ),
            output_table=config.price_table,
            hash_namespace=hash_namespace,
        )
        super().__init__(config=config, output_table=output_table, hash_namespace=hash_namespace)

    def dependencies(self):
        return {"prices": self.prices}

    def update(self):
        # Read the preceding sessions too so incremental results retain a full window.
        prices = self.prices.get_df_between_dates(
            start_date=self.config.offset_start,
            dimension_filters={"symbol": list(self.config.symbols)},
        )
        return moving_average(
            prices,
            window_sessions=self.config.window_sessions,
            after=own_progress(self.update_statistics, self.config.symbols),
        )


def build_pipeline(root: Literal["returns", "volatility", "average"] = "returns"):
    if root == "returns":
        return DailyReturns(
            config=ReturnConfig(price_table=DailyClose),
            output_table=DailyReturn,
            hash_namespace="market-tutorial",
        )
    if root == "volatility":
        return RollingVolatility(
            config=VolatilityConfig(price_table=DailyClose, return_table=DailyReturn),
            output_table=VolatilityTable,
            hash_namespace="market-tutorial",
        )
    if root == "average":
        return MovingAverage(
            config=AverageConfig(price_table=DailyClose),
            output_table=AverageTable,
            hash_namespace="market-tutorial",
        )
    raise ValueError(f"Unknown tutorial root: {root!r}")


def run_together(node_job: str | None = None):
    """Run the volatility and the moving average as one invocation.

    Their graphs are Prices → Returns → Volatility and Prices → Average. The library
    joins them into one graph of four updaters in which the prices update once.
    Calling ``run()`` on each would update the prices twice, in two invocations.

    With ``node_job``, the name of the repository's node Job, each of the four updaters
    runs in its own run of that Job: the returns and the moving average, which only
    need the prices, run at the same time. It needs a hosted runtime.
    """
    updaters = [build_pipeline("volatility"), build_pipeline("average")]
    print(f"Tutorial roots: {' + '.join(type(updater).__name__ for updater in updaters)}", flush=True)
    try:
        outcomes = run_updaters(updaters, node_job=node_job)
    except UpdatersFailedError as failure:
        # Raised after everything that could run has run. A failed DailyReturns blocks
        # the volatility only: the moving average does not need it and still succeeds.
        print(json.dumps(_states(failure.outcomes), indent=2), flush=True)
        raise
    return {"root": "together", "updaters": _states(outcomes), "completed": True}


def _states(outcomes):
    return {type(outcome.updater).__name__: outcome.state for outcome in outcomes}


def run_pipeline(
    root: Literal["returns", "volatility", "average", "together"] = "returns",
    node_job: str | None = None,
):
    if root == "together":
        return run_together(node_job)
    updater = build_pipeline(root)
    print(f"Tutorial root: {type(updater).__name__}", flush=True)
    # Invoke only the selected root. The library executes its declared dependencies.
    failed, _ = updater.run(node_job=node_job)
    if failed:
        raise RuntimeError(
            "The update cycle reported a failure; inspect the updater logs before retrying."
        )
    return {"root": type(updater).__name__, "update_hash": updater.update_hash, "completed": True}
