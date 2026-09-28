"""A price producer and a dependent return producer using the MetaTables client."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from metatables import PlatformTimeIndexMetaTable, TimeIndexTableUpdateConfig, TimeIndexTableUpdater

from .frames import FIXTURE_NAME, START, SYMBOLS, daily_returns, recorded_prices
from .tables import DailyClose, DailyReturn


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


class RecordedPrices(TimeIndexTableUpdater):
    def dependencies(self):
        return {}

    def update(self):
        return recorded_prices(
            symbols=self.config.symbols,
            start=self.config.offset_start,
            after=self.update_statistics.get_max_time_in_update_statistics(),
        )


class ReturnConfig(PriceConfig):
    price_table: type[PlatformTimeIndexMetaTable] = Field(
        description="Migrated price table consumed by this producer.",
    )


class DailyReturns(TimeIndexTableUpdater):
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
        # This finite sample is small; retain history so the next return has its prior close.
        prices = self.prices.get_df_between_dates(
            start_date=self.config.offset_start,
            dimension_filters={"symbol": list(self.config.symbols)},
        )
        return daily_returns(
            prices,
            after=self.update_statistics.get_max_time_in_update_statistics(),
        )


def run_pipeline():
    updater = DailyReturns(
        config=ReturnConfig(price_table=DailyClose),
        output_table=DailyReturn,
        hash_namespace="market-tutorial",
    )
    failed, _ = updater.run()
    if failed:
        raise RuntimeError(
            "The update cycle reported a failure; inspect the updater logs before retrying."
        )
    return {"update_hash": updater.update_hash, "completed": True}
