"""Physical time-index reads and suffix deletion use only a disposable schema."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from api.backend.domain.data_source_rules import DataSourceCapabilities
from api.backend.integrations.django_data_sources import ConnectionSettings, RuntimeDataSource
from api.backend.integrations.postgresql_table_delete import drop_postgresql_table
from api.backend.integrations.postgresql_introspection import introspect_postgresql_table
from api.backend.integrations.postgresql_time_index_delete import (
    delete_postgresql_time_index_tail,
)
from api.backend.integrations.postgresql_time_index_queries import (
    fetch_postgresql_time_index_query,
)
from api.backend.integrations.postgresql_time_index_write import (
    write_postgresql_time_index_chunk,
)
from api.backend.integrations.postgresql_time_index_stats import (
    fetch_postgresql_index_statistics,
)


def test_disposable_postgresql_time_index_reads_and_suffix_delete():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.path != "/metatables_stage1_physical"
    ):
        pytest.fail("Physical test requires the dedicated local MetaTables database")
    source_uid, organization_uid, environment_uid = (uuid4() for _ in range(3))
    source = RuntimeDataSource(
        uid=source_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        class_type="postgresql",
        status="AVAILABLE",
        capabilities=DataSourceCapabilities(
            uid=source_uid,
            organization_uid=organization_uid,
            storage_access_mode="read_write",
            default_schema="public",
            enabled_capabilities=frozenset(
                {"supports_postgresql_connection", "supports_time_indexed_fetch",
                 "supports_dynamic_tables", "supports_table_ddl", "supports_table_introspection"}
            ),
        ),
        connection=ConnectionSettings(
            host=parsed.hostname,
            port=parsed.port or 5432,
            database_name="metatables_stage1_physical",
            database_user=parsed.username or "postgres",
            password=parsed.password,
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        ),
    )
    schema = "mt_query_" + uuid4().hex[:12]
    relation = sql.Identifier(schema, "observations")
    admin = psycopg2.connect(url)
    try:
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cursor.execute(
                sql.SQL(
                    "CREATE TABLE {} (observed_at timestamptz NOT NULL, "
                    "asset_uid text NOT NULL, value integer NOT NULL)"
                ).format(relation)
            )
            cursor.execute(
                sql.SQL("INSERT INTO {} VALUES (%s, %s, %s), (%s, %s, %s), "
                        "(%s, %s, %s), (%s, %s, %s)").format(relation),
                (
                    "2026-09-26T10:00:00Z", "a", 1,
                    "2026-09-27T10:00:00Z", "a", 2,
                    "2026-09-26T10:00:00Z", "b", 3,
                    "2026-09-28T10:00:00Z", "b", 4,
                ),
            )
        shape = introspect_postgresql_table(
            source=source, physical_schema=schema, physical_table_name="observations"
        )
        assert [column["name"] for column in shape["columns"]] == [
            "observed_at", "asset_uid", "value"
        ]
        assert isinstance(shape["indexes"], list)
        assert isinstance(shape["constraints"], list)
        common = dict(
            source=source,
            physical_schema=schema,
            physical_table_name="observations",
            time_index_name="observed_at",
            identity_dimensions=("asset_uid",),
        )
        page = fetch_postgresql_time_index_query(
            **common,
            allowed_columns=(),
            start_date=datetime(2026, 9, 26, tzinfo=timezone.utc),
            dimension_filters={"asset_uid": ["a"]},
            limit=1,
        )
        assert [row["value"] for row in page["results"]] == [1]
        assert page["next_offset"] == 1
        latest = fetch_postgresql_time_index_query(
            **common,
            allowed_columns=("observed_at", "asset_uid", "value"),
            latest=True,
        )
        assert {row["asset_uid"]: row["value"] for row in latest} == {"a": 2, "b": 4}
        snapshot = delete_postgresql_time_index_tail(
            **common,
            after_date="2026-09-27T00:00:00Z",
            dimension_filters={"asset_uid": ["a"]},
            index_coordinates=None,
            dimension_range_map=None,
        )
        assert snapshot.deleted_count == 1
        assert snapshot.table_empty is False
        assert snapshot.multi_index_stats["index_progress"]["a"].startswith("2026-09-26")
        assert snapshot.multi_index_stats["index_progress"]["b"].startswith("2026-09-28")
        current = fetch_postgresql_index_statistics(
            **common,
        )
        assert current.coordinate_max["a"].startswith("2026-09-26")
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(relation))
            assert cursor.fetchone()[0] == 3
        written = write_postgresql_time_index_chunk(
            **common,
            allowed_columns=(),
            records=[
                {"observed_at": "2026-09-26T10:00:00Z", "asset_uid": "a", "value": 11},
                {"observed_at": "2026-09-29T10:00:00Z", "asset_uid": "a", "value": 12},
            ],
            overwrite=True,
        )
        assert written.inserted_count == 2
        assert written.multi_index_stats["index_progress"]["a"].startswith("2026-09-29")
        with admin, admin.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT asset_uid, value FROM {} ORDER BY asset_uid, value").format(relation)
            )
            assert cursor.fetchall() == [("a", 11), ("a", 12), ("b", 3), ("b", 4)]
        drop_postgresql_table(
            source=source, physical_schema=schema, physical_table_name="observations"
        )
        with admin, admin.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", (f'{schema}.observations',))
            assert cursor.fetchone()[0] is None
    finally:
        try:
            with admin, admin.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
                )
        finally:
            admin.close()
