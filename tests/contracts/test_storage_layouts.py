"""Behavioral checks for the first ported time-index table contract."""

import pytest

from api.backend.contracts.storage_layouts import (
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
