"""A row a constraint refuses names the constraint and the value, through client and API (#157)."""

from __future__ import annotations

import pytest

from metatables.examples.tutorial import updaters as tutorial
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime  # noqa: F401


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_prices_of_an_unregistered_asset_name_the_foreign_key_and_the_symbol(api_runtime):
    from metatables import TransferConstraintError
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial.tables import DailyClose

    setup_metatables()  # The tables, but no asset: every price refers to a missing one.
    prices = tutorial.RecordedPrices(
        config=tutorial.PriceConfig(symbols=("QQQ",)), output_table=DailyClose,
        hash_namespace="market-tutorial",
    )
    with pytest.raises(TransferConstraintError) as failed:
        prices.run()
    refused = failed.value
    assert (refused.kind, refused.columns, refused.value) == ("foreign_key", ("symbol",), "QQQ")
    assert refused.constraint and "symbol" in refused.constraint
    assert "symbol = 'QQQ' has no row" in str(refused)
