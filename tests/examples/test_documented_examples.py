"""Execute the checked-in guide assets against local contracts and disposable storage."""
from datetime import datetime, timezone
from uuid import uuid4

import pandas as pd
from pandas.testing import assert_frame_equal

from metatables import (
    UpdateStatistics,
    external_registered_registration_request_from_sqlalchemy_model,
    table_contract_from_sqlalchemy_model,
)
from metatables.api.backend.contracts.table_contracts import normalize_table_contract
from metatables.examples.external_table import positions
from metatables.examples.query import account_query
from metatables.examples.tables import Account, Balance
from metatables.examples.updater import BalanceConfig, BalanceUpdater, sample_balances


def test_managed_contracts_have_physical_identity_foreign_key_and_unique_grain():
    account = table_contract_from_sqlalchemy_model(Account)
    balance = table_contract_from_sqlalchemy_model(Balance)
    for contract in (account, balance):
        normalized = normalize_table_contract(
            contract.model_dump(mode="json", exclude_none=True), management_mode="platform_managed",
            allow_platform_managed_physical_table_name=True,
        )
        assert normalized["physical"]["schema"] == "ledger"
    assert (account.physical.table_name, balance.physical.table_name) == ("account", "balance")
    assert next(iter(Balance.__table__.c.account_uid.foreign_keys)).column is Account.__table__.c.uid
    assert any(
        index.unique and [column.name for column in index.columns] == ["time_index", "account_uid"]
        for index in Balance.__table__.indexes
    )


def test_external_registration_preserves_physical_name_and_lifecycle():
    request = external_registered_registration_request_from_sqlalchemy_model(
        positions, data_source_uid=str(uuid4()),
    )
    assert request.management_mode == "external_registered"
    assert request.table_contract.physical.table_name == "external_positions"
    assert request.provisioning is None


def test_compiled_example_keeps_user_input_bound_and_selects_source():
    uid = str(uuid4())
    query = account_query(uid, "O'Reilly", dialect="postgresql")
    assert "O'Reilly" not in query.statement.sql
    assert "O'Reilly" in query.statement.parameters.values()
    assert query.data_source_uid == uid
    assert "scope" not in query.model_dump()


def test_updater_example_is_incremental_and_matches_output_grain():
    config = BalanceConfig(account_uid=uuid4(), start=datetime(2026, 1, 1, tzinfo=timezone.utc))
    first = sample_balances(config)
    assert first.index.names == ["time_index", "account_uid"]
    assert first.index.get_level_values("time_index").dtype == pd.DatetimeTZDtype(unit="ns", tz="UTC")
    assert first.columns.tolist() == ["balance"]
    later = sample_balances(config, datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert len(later) == 1 and later.iloc[0].balance == 103.0
    assert sample_balances(config, first.index.get_level_values("time_index").max()).empty


def test_updater_example_starts_each_account_after_its_own_rows():
    # Every account writes to Balance: another account's newer rows must not cut a backfill.
    from types import SimpleNamespace

    start, last = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc)
    written, new = uuid4(), uuid4()
    stats = UpdateStatistics(global_index_progress={"max": last}, index_progress={str(written): last})

    def update(account):
        config = BalanceConfig(account_uid=account, start=start)
        return BalanceUpdater.update(SimpleNamespace(config=config, update_statistics=stats))

    assert update(written).empty
    assert_frame_equal(update(new), sample_balances(BalanceConfig(account_uid=new, start=start)))


def test_bounded_reader_example_consumes_each_page(monkeypatch):
    from types import SimpleNamespace

    from metatables import TimeIndexTableRef
    from metatables.examples.bounded_reader import process_balances
    first, second = pd.DataFrame({"balance": [1]}), pd.DataFrame({"balance": [2]})
    def pages(**options):
        assert options["page_size"] == 500
        assert options["max_rows"] == 1_000_000
        yield first
        yield second
    monkeypatch.setattr(TimeIndexTableRef, "from_uid", lambda uid: SimpleNamespace(iter_batches=pages))
    consumed = []
    process_balances(str(uuid4()), None, None, consumed.append)
    assert consumed[0] is first and consumed[1] is second
