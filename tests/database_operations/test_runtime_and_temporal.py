"""Database operations use current DataSource capability admission."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pandas as pd
import psycopg2
import pytest

from api.backend.database_operations import database_operations, postgresql, temporal, timescaledb
from api.backend.database_operations.runtime import DatabaseOperationError
from api.backend.database_operations.validation import DatabaseValidationError
from api.backend.domain.data_source_rules import (
    CAPABILITIES,
    DataSourceAdmissionError,
    DataSourceCapabilities,
)
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource


def make_source(*, kind="postgresql", access="read_write", capabilities=CAPABILITIES):
    uid, org, env = uuid4(), uuid4(), uuid4()
    return RuntimeDataSource(
        uid=uid, organization_uid=org, environment_uid=env, class_type=kind, status="AVAILABLE",
        capabilities=DataSourceCapabilities(
            uid=uid, organization_uid=org, storage_access_mode=access,
            default_schema="public", enabled_capabilities=frozenset(capabilities),
        ),
        connection=ConnectionSettings(
            host="db.test", port=5432, database_name="analytics", database_user="runtime",
            password="never-print-this", ssl_mode="verify-full", default_schema="public",
            default_charset=None, connection_timezone=None,
            tls_ca_certificate="private-ca", tls_client_certificate="private-cert",
            tls_client_key="private-key",
        ),
    )


def test_database_operation_inventory_is_present():
    root = Path(__file__).resolve().parents[2]
    inventory = json.loads((root / "tests/contracts/database_operations.json").read_text())
    for name, module in (("postgresql", postgresql), ("timescaledb", timescaledb), ("temporal", temporal)):
        expected = inventory[name]
        for function in expected["functions"] + expected["aliases"]:
            assert callable(getattr(module, function))
        for cls, methods in expected["classes"].items():
            for method in methods:
                assert callable(getattr(getattr(module, cls), method))


def test_temporal_normalization_and_copy_preserve_dates_and_utc():
    record = temporal.normalize_temporal_record_values(
        {"day": "2026-09-28", "observed": "2026-09-28T12:30:00+02:00", "value": 7},
        {"day": "date", "observed": "datetime", "value": "int"},
    )
    assert record["day"] == date(2026, 9, 28)
    assert record["observed"] == datetime(2026, 9, 28, 10, 30, tzinfo=timezone.utc)
    serialized = temporal.serialize_temporal_dataframe_columns_for_copy(
        pd.DataFrame([record]), {"day": "date", "observed": "datetime"}
    )
    assert serialized.iloc[0]["observed"] == "2026-09-28T10:30:00Z"
    assert serialized.iloc[0]["day"] == "2026-09-28"


@pytest.mark.parametrize("value", ["2026-09-28T10:30:00", datetime(2026, 9, 28)])
def test_temporal_naive_datetimes_are_rejected(value):
    with pytest.raises(temporal.TemporalValueError) as raised:
        temporal.normalize_datetime_value(value, field="observed", column_name="observed")
    assert raised.value.column_name == "observed"


def test_runtime_owns_tls_material_and_expires_even_on_failure():
    source = make_source()
    paths = []
    with pytest.raises(RuntimeError, match="synthetic"):
        with database_operations(source, access="read") as bound:
            query = parse_qs(urlsplit(bound.connection_uri).query)
            assert query["options"] == ["-c default_transaction_read_only=on"]
            assert "options=-c%20default_transaction_read_only%3Don" in bound.connection_uri
            for key in ("sslrootcert", "sslcert", "sslkey"):
                path = Path(query[key][0]); paths.append(path)
                assert path.exists() and path.stat().st_mode & 0o077 == 0
            assert "never-print-this" not in repr(bound)
            raise RuntimeError("synthetic")
    assert all(not path.exists() for path in paths)
    with pytest.raises(DatabaseOperationError, match="context_closed"):
        _ = bound.connection_uri


def test_runtime_blocks_writes_and_connection_overrides_before_connect(monkeypatch):
    def fail_connect(*args, **kwargs):
        pytest.fail("Rejected operation attempted a connection")
    monkeypatch.setattr(psycopg2, "connect", fail_connect)
    with database_operations(make_source(access="read_only"), access="read") as bound:
        with pytest.raises(DatabaseOperationError, match="readonly_context"):
            bound.truncate_tables_data(table_names=["events"])
        with pytest.raises(DatabaseOperationError, match="override_forbidden"):
            bound.call("execute_query", query="SELECT 1", connection_uri="postgresql://override")
    with pytest.raises(DataSourceAdmissionError):
        with database_operations(make_source(access="read_only"), access="write"):
            pytest.fail("Read-only source admitted a write context")


def test_missing_operation_capability_is_rejected_before_connect(monkeypatch):
    source = make_source(capabilities={"supports_postgresql_connection"})
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: pytest.fail("Unexpected connection"))
    with database_operations(source, access="read") as bound:
        with pytest.raises(DataSourceAdmissionError):
            bound.call("fetch_postgresql_time_indexed_data", table_name="events")


def test_runtime_dispatch_binds_the_current_source_and_schema(monkeypatch):
    observed = {}
    def fetch(connection_uri, table_name, schema_name=None):
        observed.update(uri=connection_uri, schema=schema_name, table=table_name)
        return pd.DataFrame([{ "value": 9 }])
    monkeypatch.setattr(postgresql, "execute_query_as_df", fetch)
    with database_operations(make_source(), access="read") as bound:
        result = bound.call("execute_query_as_df", table_name="events")
    assert result.iloc[0]["value"] == 9
    assert observed["schema"] == "public"
    assert urlsplit(observed["uri"]).hostname == "db.test"


def test_timescale_policies_are_bound_and_capability_checked(monkeypatch):
    seen = {}
    def policy(connection_uri, table_name, compress_after, schema_name=None):
        seen.update(table=table_name, interval=compress_after, schema=schema_name)
        return {"applied": True}
    monkeypatch.setattr(timescaledb, "add_compression_policy", policy)
    with database_operations(make_source(kind="timescale_db"), access="write") as bound:
        assert bound.call("add_compression_policy", table_name="events", compress_after="7 days") == {"applied": True}
    assert seen == {"table": "events", "interval": "7 days", "schema": "public"}
    with database_operations(make_source(), access="write") as bound:
        with pytest.raises(DatabaseOperationError, match="timescaledb_data_source_required"):
            bound.call("add_compression_policy", table_name="events", compress_after="7 days")


def test_legacy_create_refuses_existing_table_without_drop(monkeypatch):
    from types import SimpleNamespace
    ops = postgresql.PostgreSQLOperations()
    monkeypatch.setattr(ops, "get_all_table_names", lambda **_kwargs: ["events"])
    monkeypatch.setattr(ops, "delete_table", lambda *_args: pytest.fail("Existing table was dropped"))
    with pytest.raises(DatabaseValidationError) as raised:
        ops._create_multi_index_base_table(SimpleNamespace(table_name="events"))
    assert "physical_table_name" in raised.value.message_dict


def test_standalone_query_closes_connection(monkeypatch):
    connection = MagicMock()
    connection.__enter__.return_value = connection
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.description = [("value",)]
    cursor.fetchall.return_value = [(3,)]
    monkeypatch.setattr(psycopg2, "connect", lambda *_args, **_kwargs: connection)
    assert postgresql.execute_query_as_df("postgresql://fixture", "SELECT 3").iloc[0]["value"] == 3
    connection.close.assert_called_once()


def test_metadata_creation_quotes_names_and_uses_selected_schema(monkeypatch):
    from types import SimpleNamespace
    ops = postgresql.PostgreSQLOperations()
    seen = {}
    monkeypatch.setattr(ops, "get_all_table_names", lambda **kwargs: seen.update(kwargs) or [])
    monkeypatch.setattr(ops, "execute_query", lambda query: seen.update(query=query))
    metadata = SimpleNamespace(
        table_name='events"quoted', physical_schema="data_schema", foreign_keys=[],
        get_time_indexed_column_types_by_name=lambda: {"observed_at": "datetime", 'val"ue': "int"},
        get_time_indexed_index_names=lambda: ["observed_at"],
    )
    ops._create_multi_index_base_table(metadata)
    assert seen["schema_name"] == "data_schema"
    assert 'CREATE TABLE "data_schema"."events""quoted"' in seen["query"]
    assert '"observed_at" TIMESTAMP WITH TIME ZONE NOT NULL' in seen["query"]
    assert '"val""ue" BIGINT' in seen["query"]
