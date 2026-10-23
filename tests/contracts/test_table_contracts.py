"""Relational table contract normalization and validation."""

from __future__ import annotations

from uuid import uuid4

import pytest

from metatables.api.backend.contracts.table_contracts import (
    ContractValidationError,
    normalize_table_contract,
)


def _contract(*, table_name: str | None = "asset") -> dict:
    return {
        "version": "relational-table.v1",
        "physical": {"schema": "analytics", "table_name": table_name},
        "columns": [
            {"name": "uid", "data_type": "uuid", "nullable": False, "primary_key": True},
            {"name": "MONTO_COMISIÓN", "data_type": "float64"},
            {"name": "Column 0", "data_type": "float64"},
        ],
        "indexes": [{"name": "by_amount", "columns": ["MONTO_COMISIÓN", "Column 0"]}],
    }


def test_external_registration_keeps_quoted_columns_and_normalizes_projection() -> None:
    contract = _contract()
    contract["foreign_keys"] = [
        {
            "source_columns": ["uid"],
            "target_meta_table_uid": str(uuid4()),
            "target_columns": ["uid"],
            "on_delete": "SET_NULL",
        }
    ]
    normalized = normalize_table_contract(contract, management_mode="external_registered")
    assert normalized["physical"] == {"schema": "analytics", "table_name": "asset", "relation_kind": "table"}
    assert [column["name"] for column in normalized["columns"]] == [
        "uid",
        "MONTO_COMISIÓN",
        "Column 0",
    ]
    assert normalized["indexes"][0]["columns"] == ["MONTO_COMISIÓN", "Column 0"]
    assert normalized["foreign_keys"][0]["on_delete"] == "set null"
    assert normalized["foreign_keys"][0]["name"] is None
    assert "server_default" not in normalized["columns"][0]


def test_platform_managed_name_and_uuid_default_follow_backend_rules() -> None:
    contract = _contract(table_name=None)
    normalized = normalize_table_contract(contract, management_mode="platform_managed")
    assert normalized["physical"]["table_name"] is None
    assert normalized["columns"][0]["server_default"] == "gen_random_uuid()"

    contract["physical"]["table_name"] = "asset"
    with pytest.raises(ContractValidationError) as captured:
        normalize_table_contract(contract, management_mode="platform_managed")
    assert captured.value.code == "unsupported_platform_managed_physical_table_name"
    assert captured.value.field == "table_contract.physical.table_name"
    assert (
        normalize_table_contract(
            contract,
            management_mode="platform_managed",
            allow_platform_managed_physical_table_name=True,
        )["physical"]["table_name"]
        == "asset"
    )


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda contract: contract.update(version="future.v2"), "unsupported_contract_version"),
        (
            lambda contract: contract["columns"].append({"name": "uid", "data_type": "uuid"}),
            "duplicate_column",
        ),
        (
            lambda contract: contract["columns"].append(
                {"name": "bad\x00name", "data_type": "text"}
            ),
            "invalid_column_name",
        ),
        (
            lambda contract: contract["columns"][0].update(backend_type="uuid; DROP TABLE x"),
            "invalid_backend_type",
        ),
        (
            lambda contract: contract["indexes"][0].update(columns=["missing"]),
            "unknown_index_column",
        ),
        (
            lambda contract: contract.update(
                foreign_keys=[
                    {
                        "source_columns": ["missing"],
                        "target_meta_table_uid": str(uuid4()),
                        "target_columns": ["uid"],
                    }
                ]
            ),
            "unknown_foreign_key_column",
        ),
        (
            lambda contract: contract["physical"].update(table_name="not.qualified"),
            "invalid_identifier",
        ),
    ],
)
def test_rejects_invalid_or_dangerous_contracts(change, code: str) -> None:
    contract = _contract()
    change(contract)
    with pytest.raises(ContractValidationError) as captured:
        normalize_table_contract(contract)
    assert captured.value.code == code


def test_external_requires_a_physical_table_name() -> None:
    with pytest.raises(ContractValidationError) as captured:
        normalize_table_contract(_contract(table_name=None), management_mode="external_registered")
    assert captured.value.code == "required"
    assert captured.value.field == "table_contract.physical.table_name"


def test_sqlalchemy_comment_and_doc_fill_only_missing_descriptions() -> None:
    from sqlalchemy import Float, String
    from sqlalchemy.orm import DeclarativeBase, mapped_column

    from metatables import (
        PlatformManagedMetaTable,
        platform_managed_registration_request_from_sqlalchemy_model,
    )

    class Base(DeclarativeBase):
        pass

    class Quote(PlatformManagedMetaTable, Base):
        __tablename__ = "market__quote"
        __table_args__ = {"comment": "Quotes from the database comment."}
        __metatable_namespace__ = "market"

        symbol = mapped_column(String(12), primary_key=True, comment="Ticker symbol.")
        bid = mapped_column(Float, doc="Best bid.")
        ask = mapped_column(Float, comment="Ignored.", info={"description": "Best ask."})

    request = platform_managed_registration_request_from_sqlalchemy_model(
        Quote, data_source_uid="00000000-0000-0000-0000-000000000001"
    )
    descriptions = {column.name: column.description for column in request.table_contract.columns}
    assert descriptions == {"symbol": "Ticker symbol.", "bid": "Best bid.", "ask": "Best ask."}
    assert request.description == "Quotes from the database comment."
    Quote.__metatable_description__ = "Top-of-book quotes."
    assert platform_managed_registration_request_from_sqlalchemy_model(
        Quote, data_source_uid="00000000-0000-0000-0000-000000000001"
    ).description == "Top-of-book quotes."


def _encrypted(**extra) -> dict:
    return {"name": "api_key", "data_type": "string", "encryption": {"secret": "LEDGER_DATA_KEY"}, **extra}


def test_encrypted_columns_are_kept_and_refused_where_equality_matters() -> None:
    contract = _contract()
    contract["columns"].append(_encrypted())
    normalized = normalize_table_contract(contract, management_mode="alembic_managed")
    assert normalized["columns"][-1]["encryption"] == {"secret": "LEDGER_DATA_KEY"}
    assert "encryption" not in normalized["columns"][0]

    for column, code in (
        (_encrypted(primary_key=True), "encrypted_column_key"),
        (_encrypted(unique=True), "encrypted_column_key"),
        (_encrypted(server_default="'x'"), "encrypted_column_key"),
        (_encrypted(data_type="float64"), "encrypted_column_type"),
        ({"name": "api_key", "data_type": "string", "encryption": {"secret": " "}}, "required"),
        ({"name": "api_key", "data_type": "string", "encryption": {"key": "x"}}, "invalid_encryption"),
        ({"name": "api_key", "data_type": "string", "encryption": "LEDGER"}, "invalid_encryption"),
    ):
        contract = _contract()
        contract["columns"].append(column)
        with pytest.raises(ContractValidationError) as captured:
            normalize_table_contract(contract, management_mode="alembic_managed")
        assert captured.value.code == code, column

    contract = _contract()
    contract["columns"].append(_encrypted())
    contract["indexes"].append({"name": "by_key", "columns": ["api_key"]})
    with pytest.raises(ContractValidationError) as indexed:
        normalize_table_contract(contract, management_mode="alembic_managed")
    assert indexed.value.code == "encrypted_column_indexed"

    contract = _contract()
    contract["columns"].append(_encrypted())
    contract["foreign_keys"] = [{"source_columns": ["api_key"], "target_meta_table_uid": str(uuid4()),
                                 "target_columns": ["uid"]}]
    with pytest.raises(ContractValidationError) as referencing:
        normalize_table_contract(contract, management_mode="alembic_managed")
    assert referencing.value.code == "encrypted_column_foreign_key"

    contract = _contract()
    contract["columns"].append(_encrypted())
    with pytest.raises(ContractValidationError) as external:
        normalize_table_contract(contract, management_mode="external_registered")
    assert external.value.code == "encrypted_column_external"
