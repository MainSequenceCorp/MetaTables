"""The local helper port runs only against a disposable dedicated DB schema."""

import os
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pandas as pd
import psycopg2
import pytest
from psycopg2 import sql
from test_runtime_and_temporal import make_source

from api.backend.backends.adapters.maintenance import database_operations
from api.backend.backends.adapters.maintenance.validation import DatabaseValidationError
from api.backend.integrations.runtime_data_sources import ConnectionSettings


def test_port_queries_copy_latest_truncate_and_timescale_status_in_disposable_schema():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or parsed.path != "/metatables_test_physical":
        pytest.fail("Physical test requires the dedicated local MetaTables database")
    schema = "mt_conn_port_" + uuid4().hex[:12]
    source = make_source()
    source = replace(source, connection=ConnectionSettings(
        host=parsed.hostname, port=parsed.port or 5432, database_name="metatables_test_physical",
        database_user=unquote(parsed.username or "postgres"), password=unquote(parsed.password) if parsed.password else None,
        ssl_mode="disable", default_schema=schema, default_charset=None, connection_timezone=None,
        tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None,
    ), capabilities=replace(source.capabilities, default_schema=schema))
    admin = psycopg2.connect(url)
    try:
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        with database_operations(source, access="write") as db:
            metadata = SimpleNamespace(
                table_name="events", physical_schema=schema, foreign_keys=[],
                get_time_indexed_column_types_by_name=lambda: {
                    "observed_at": "datetime", "asset": "str", "details": "jsonb", "value": "int"
                },
                get_time_indexed_index_names=lambda: ["observed_at", "asset"],
                get_time_indexed_indexes=lambda: [],
            )
            db.create_multi_index_table_for_metadata(metadata)
            rows = pd.DataFrame([
                {"observed_at": "2026-09-27T10:00:00Z", "asset": "a", "details": {"key": "first"}, "value": 1},
                {"observed_at": "2026-09-28T10:00:00Z", "asset": "a", "details": {"key": "second"}, "value": 2},
            ])
            db.call("bulk_update_time_indexed_table", table_name="events", serialized_data_frame=rows,
                    overwrite=False, grouped_dates=None, time_index_name="observed_at",
                    index_names=["observed_at", "asset"], table_is_empty=True, use_chunks=False,
                    column_types_by_name=metadata.get_time_indexed_column_types_by_name())
            with pytest.raises(DatabaseValidationError):
                db.create_multi_index_table_for_metadata(metadata)
        with database_operations(source, access="read") as db:
            frame = db.call("execute_query_as_df", query=f'SELECT * FROM "{schema}"."events" ORDER BY observed_at')
            assert frame["value"].tolist() == [1, 2]
            assert frame.iloc[0]["details"] == {"key": "first"}
            latest = db.call("get_last_row_type1", table_name=f"{schema}.events", time_index_name="observed_at")
            assert latest["observed_at"] == datetime(2026, 9, 28, 10, tzinfo=timezone.utc)
            assert db.get_all_table_names() == ["events"]
            status = db.call("get_postgresql_database_status")
            assert status["table_count"] == 1
        with database_operations(source, access="write") as db:
            assert db.truncate_tables_data(table_names=["events"], schema_name=schema)["truncated"] is True
        with database_operations(replace(source, class_type="timescale_db"), access="read") as db:
            status = db.call("get_timescaledb_extension_status")
            assert isinstance(status["timescaledb_installed"], bool)
    finally:
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()
