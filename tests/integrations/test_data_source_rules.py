"""Storage access constraints are independent of actor roles and table grants."""

from types import SimpleNamespace

import pytest

from metatables.api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    require_data_source_access,
)


@pytest.mark.parametrize("access", ["read", "write"])
def test_read_write_source_allows_storage_access(access):
    require_data_source_access(SimpleNamespace(storage_access_mode="read_write"), access=access)


def test_read_only_source_allows_reads_and_blocks_writes():
    source = SimpleNamespace(storage_access_mode="read_only")
    require_data_source_access(source, access="read")
    with pytest.raises(DataSourceAdmissionError) as captured:
        require_data_source_access(source, access="write")
    assert (captured.value.code, captured.value.status_code) == ("data_source_write_blocked", 403)


@pytest.mark.parametrize("access", ["read", "write"])
def test_disabled_source_blocks_all_storage_access(access):
    with pytest.raises(DataSourceAdmissionError) as captured:
        require_data_source_access(SimpleNamespace(storage_access_mode="disabled"), access=access)
    assert (captured.value.code, captured.value.status_code) == (
        "data_source_runtime_access_disabled",
        403,
    )


def test_unknown_access_and_storage_mode_are_rejected():
    with pytest.raises(ValueError, match="Unknown storage_access_mode"):
        require_data_source_access(
            SimpleNamespace(storage_access_mode="unrecognized"), access="read"
        )
    with pytest.raises(ValueError, match="access must be read or write"):
        require_data_source_access(
            SimpleNamespace(storage_access_mode="read_write"), access="unrecognized"
        )
