"""Execute the checked-in guide assets against local contracts and disposable storage."""
from datetime import datetime, timezone
from uuid import uuid4

import pandas as pd
import pytest

from api.backend.contracts.table_contracts import normalize_table_contract
from examples.external_table import positions
from examples.local_storage import round_trip
from examples.query import account_query
from examples.tables import Account, Balance
from examples.updater import BalanceConfig, sample_balances
from metatables import (
    external_registered_registration_request_from_sqlalchemy_model,
    table_contract_from_sqlalchemy_model,
)


def test_managed_contracts_have_physical_identity_foreign_key_and_unique_grain():
    account = table_contract_from_sqlalchemy_model(Account)
    balance = table_contract_from_sqlalchemy_model(Balance)
    for contract in (account, balance):
        normalized = normalize_table_contract(
            contract.model_dump(mode="json", exclude_none=True), management_mode="platform_managed",
            allow_platform_managed_physical_table_name=True,
        )
        assert normalized["physical"]["table_name"].startswith("ledger__")
    assert next(iter(Balance.__table__.c.account_uid.foreign_keys)).column is Account.__table__.c.uid
    assert any(
        index.unique and [column.name for column in index.columns] == ["time_index", "account_uid"]
        for index in Balance.__table__.indexes
    )


def test_external_registration_preserves_physical_name_and_lifecycle():
    request = external_registered_registration_request_from_sqlalchemy_model(
        positions, data_source_uid=str(uuid4()), namespace="positions",
    )
    assert request.management_mode == "external_registered"
    assert request.table_contract.physical.table_name == "external_positions"
    assert request.provisioning is None


def test_compiled_example_keeps_user_input_bound_and_declares_table_scope():
    uid = str(uuid4())
    query = account_query(uid, "O'Reilly")
    assert "O'Reilly" not in query.statement.sql
    assert "O'Reilly" in query.statement.parameters.values()
    assert query.scope.tables[0].meta_table_uid == uid
    assert query.scope.tables[0].access == "read"


def test_updater_example_is_incremental_and_matches_output_grain():
    config = BalanceConfig(account_uid=uuid4(), start=datetime(2026, 1, 1, tzinfo=timezone.utc))
    first = sample_balances(config)
    assert first.index.names == ["time_index", "account_uid"]
    assert first.index.get_level_values("time_index").dtype == pd.DatetimeTZDtype(unit="ns", tz="UTC")
    assert first.columns.tolist() == ["balance"]
    later = sample_balances(config, datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert len(later) == 1 and later.iloc[0].balance == 103.0
    assert sample_balances(config, first.index.get_level_values("time_index").max()).empty


def test_offline_local_storage_example(tmp_path):
    frame = round_trip(tmp_path)
    assert len(frame) == 3
    assert frame.balance.tolist() == [100.0, 105.0, 103.0]


def test_offline_duckdb_example(tmp_path):
    pytest.importorskip("duckdb")
    pytest.importorskip("pyarrow")
    frame = round_trip(tmp_path, engine="duckdb")
    assert len(frame) == 3
    assert frame.balance.tolist() == [100.0, 105.0, 103.0]
