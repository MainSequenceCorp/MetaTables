"""Ported storage admission decisions never rely on a missing capability."""

from uuid import uuid4

import pytest

from api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    DataSourceCapabilities,
)


def capabilities(mode="read_write", enabled=()):
    return DataSourceCapabilities(
        uid=uuid4(),
        organization_uid=uuid4(),
        storage_access_mode=mode,
        default_schema="public",
        enabled_capabilities=frozenset(enabled),
    )


def test_read_write_capability_admission():
    source = capabilities(enabled=("supports_table_registration",))
    source.require_operation(
        operation="register", access="write", capability="supports_table_registration"
    )
    with pytest.raises(DataSourceAdmissionError) as captured:
        source.require_capability("supports_table_ddl")
    assert (captured.value.code, captured.value.status_code) == (
        "unsupported_data_source_capability",
        409,
    )


def test_read_only_and_disabled_fail_with_django_codes():
    readonly = capabilities("read_only", ("supports_table_ddl",))
    readonly.require_operation(operation="list", access="read")
    with pytest.raises(DataSourceAdmissionError) as captured:
        readonly.require_operation(
            operation="delete", access="write", capability="supports_table_ddl"
        )
    assert (captured.value.code, captured.value.status_code) == ("data_source_write_blocked", 403)
    disabled = capabilities("disabled", ("supports_readonly_sql",))
    with pytest.raises(DataSourceAdmissionError) as captured:
        disabled.require_operation(
            operation="query", access="read", capability="supports_readonly_sql"
        )
    assert (captured.value.code, captured.value.status_code) == (
        "data_source_runtime_access_disabled",
        403,
    )


def test_unknown_or_malformed_capability_snapshot_rejected():
    with pytest.raises(ValueError, match="Unknown storage_access_mode"):
        capabilities("unrecognized")
    with pytest.raises(ValueError, match="Unknown DataSource capabilities"):
        capabilities(enabled=("unknown",))
    with pytest.raises(ValueError, match="Unknown DataSource capability"):
        capabilities().require_capability("unknown")
