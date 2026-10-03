"""Time-index table contract behavior."""

import pytest

from metatables.api.backend.contracts.storage_layouts import (
    StorageLayoutValidationError,
    normalize_storage_layout,
    render_physical_index_plan,
)


def test_default_layout_preserves_time_first_identity_and_physical_index_plan():
    columns = {"observation_time": "timestamptz", "asset_uid": "uuid", "price": "numeric"}
    layout = normalize_storage_layout(
        None,
        time_index_name="observation_time",
        index_names=["observation_time", "asset_uid"],
        columns_by_name=columns,
    )

    assert layout["identity_dimensions"] == ["asset_uid"]
    assert layout["uniqueness"]["columns"] == ["observation_time", "asset_uid"]
    assert layout["tail_delete"]["scope_dimensions"] == ["asset_uid"]

    index_plan = render_physical_index_plan(
        layout,
        time_index_name="observation_time",
        index_names=["observation_time", "asset_uid"],
        columns_by_name=columns,
    )
    assert index_plan["time_idx"]["query"] == 'USING BRIN ("observation_time")'
    assert index_plan["asset_uid_idx"]["query"] == 'USING BTREE ("asset_uid")'
    assert index_plan["time_identifier_ev_idx"]["query"] == (
        '("observation_time", "asset_uid")'
    )


def test_layout_rejects_dimensions_that_disagree_with_table_contract():
    with pytest.raises(StorageLayoutValidationError) as error:
        normalize_storage_layout(
            {
                "version": 1,
                "time_index": {"name": "observation_time"},
                "identity_dimensions": ["wrong_asset"],
                "index_progress": {"grain": ["wrong_asset"]},
                "uniqueness": {"columns": ["observation_time", "wrong_asset"]},
                "tail_delete": {"scope_dimensions": ["wrong_asset"]},
            },
            time_index_name="observation_time",
            index_names=["observation_time", "asset_uid"],
            columns_by_name={"observation_time": "timestamptz", "asset_uid": "uuid"},
        )

    assert "identity_dimensions" in error.value.errors
    assert "columns" in error.value.errors


def test_layout_rejects_unknown_secondary_index_column():
    with pytest.raises(StorageLayoutValidationError) as error:
        normalize_storage_layout(
            {
                "version": 1,
                "time_index": {"name": "observation_time"},
                "identity_dimensions": [],
                "index_progress": {"grain": []},
                "uniqueness": {"columns": ["observation_time"]},
                "tail_delete": {"scope_dimensions": []},
                "secondary_indexes": [
                    {"name": "lookup_idx", "columns": ["missing_column"]}
                ],
            },
            time_index_name="observation_time",
            index_names=["observation_time"],
            columns_by_name={"observation_time": "timestamptz"},
        )

    assert "secondary_indexes" in error.value.errors


LEDGER_DIMENSIONS = ["portfolio_identifier", "event_identifier", "event_revision", "record_identifier"]
LEDGER_DERIVED_NAME = "portfolio_identifier_event_identifier_event_revision_record_identifier"


def explicit_layout(dimensions, secondary_index_name):
    return {
        "version": 1,
        "time_index": {"name": "time_index"},
        "identity_dimensions": dimensions,
        "index_progress": {"grain": dimensions},
        "uniqueness": {"columns": ["time_index", *dimensions]},
        "tail_delete": {"scope_dimensions": dimensions},
        "secondary_indexes": [{"name": secondary_index_name, "columns": dimensions}],
    }


def columns_for(dimensions):
    return {"time_index": "timestamptz", **{name: "text" for name in dimensions}}


def test_default_layout_raises_instead_of_shortening_a_derived_name_over_63_characters():
    with pytest.raises(StorageLayoutValidationError) as error:
        normalize_storage_layout(
            None,
            time_index_name="time_index",
            index_names=["time_index", *LEDGER_DIMENSIONS],
            columns_by_name=columns_for(LEDGER_DIMENSIONS),
        )

    [message] = error.value.errors["secondary_indexes"]
    assert f"'{LEDGER_DERIVED_NAME}' (70 characters)" in message
    assert "derived by joining identity_dimensions" in message
    assert "does not shorten" in message
    assert "__storage_layout__" in message


@pytest.mark.parametrize(
    ("dimensions", "valid"),
    [(["a" * 63], True), (["a" * 31, "b" * 32], False)],
)
def test_default_layout_accepts_derived_names_up_to_63_characters(dimensions, valid):
    def normalize():
        return normalize_storage_layout(
            None,
            time_index_name="time_index",
            index_names=["time_index", *dimensions],
            columns_by_name=columns_for(dimensions),
        )

    if valid:
        assert normalize()["secondary_indexes"][0]["name"] == "a" * 63
    else:
        with pytest.raises(StorageLayoutValidationError, match="64 characters"):
            normalize()


def test_explicit_secondary_index_name_unblocks_long_identity_dimensions():
    layout = normalize_storage_layout(
        explicit_layout(LEDGER_DIMENSIONS, "portfolio_event_record_lookup"),
        time_index_name="time_index",
        index_names=["time_index", *LEDGER_DIMENSIONS],
        columns_by_name=columns_for(LEDGER_DIMENSIONS),
    )

    assert layout["secondary_indexes"][0]["name"] == "portfolio_event_record_lookup"


def test_explicit_secondary_index_name_error_shows_the_declared_value():
    with pytest.raises(StorageLayoutValidationError) as error:
        normalize_storage_layout(
            explicit_layout(LEDGER_DIMENSIONS, LEDGER_DERIVED_NAME),
            time_index_name="time_index",
            index_names=["time_index", *LEDGER_DIMENSIONS],
            columns_by_name=columns_for(LEDGER_DIMENSIONS),
        )

    [message] = error.value.errors["secondary_indexes.0"]
    assert f"'{LEDGER_DERIVED_NAME}' (70 characters)" in message
    assert "derived" not in message


def test_physical_index_plan_raises_when_the_idx_suffix_would_exceed_63_characters():
    def plan(name):
        return render_physical_index_plan(
            explicit_layout(["asset_uid"], name),
            time_index_name="time_index",
            index_names=["time_index", "asset_uid"],
            columns_by_name=columns_for(["asset_uid"]),
        )

    assert f"{'a' * 59}_idx" in plan("a" * 59)
    with pytest.raises(StorageLayoutValidationError, match="at most 59 characters"):
        plan("a" * 60)


def test_client_names_the_model_before_sending_an_invalid_derived_name():
    from datetime import datetime

    from sqlalchemy import DateTime, String
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    from metatables import (
        PlatformTimeIndexMetaTable,
        time_indexed_registration_request_from_sqlalchemy_model,
    )

    class Base(DeclarativeBase):
        pass

    class PortfolioEventLedger(PlatformTimeIndexMetaTable, Base):
        __tablename__ = "ledger__portfolio_event"
        __metatable_namespace__ = "ledger"
        __metatable_identifier__ = "ledger.portfolio_event"
        __index_names__ = ["time_index", *LEDGER_DIMENSIONS]

        time_index: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
        portfolio_identifier: Mapped[str] = mapped_column(String(64), nullable=False)
        event_identifier: Mapped[str] = mapped_column(String(64), nullable=False)
        event_revision: Mapped[str] = mapped_column(String(64), nullable=False)
        record_identifier: Mapped[str] = mapped_column(String(64), nullable=False)

    with pytest.raises(ValueError, match="cannot use the default storage layout") as error:
        time_indexed_registration_request_from_sqlalchemy_model(
            PortfolioEventLedger, data_source_uid="00000000-0000-0000-0000-000000000001"
        )
    assert f"{__name__}." in str(error.value)
    assert ".PortfolioEventLedger cannot use the default storage layout" in str(error.value)
    assert LEDGER_DERIVED_NAME in str(error.value)

    PortfolioEventLedger.__storage_layout__ = explicit_layout(
        LEDGER_DIMENSIONS, "portfolio_event_record_lookup"
    )
    request = time_indexed_registration_request_from_sqlalchemy_model(
        PortfolioEventLedger, data_source_uid="00000000-0000-0000-0000-000000000001"
    )
    profile = request.table_contract["authoring"]["time_indexed"]
    assert profile["storage_layout"]["secondary_indexes"][0]["name"] == "portfolio_event_record_lookup"
