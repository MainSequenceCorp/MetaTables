"""Physical time-index reads and suffix deletion use only a disposable schema."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.postgresql_introspection import introspect_postgresql_table
from api.backend.integrations.postgresql_table_delete import drop_postgresql_table
from api.backend.integrations.postgresql_time_index_delete import (
    delete_postgresql_time_index_tail,
)
from api.backend.integrations.postgresql_time_index_queries import (
    fetch_postgresql_time_index_query,
)
from api.backend.integrations.postgresql_time_index_stats import (
    fetch_postgresql_index_statistics,
)
from api.backend.integrations.postgresql_time_index_write import (
    write_postgresql_time_index_chunk,
)
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource


def test_disposable_postgresql_time_index_reads_and_suffix_delete():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.path != "/metatables_test_physical"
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
            enabled_capabilities=CAPABILITIES,
        ),
        connection=ConnectionSettings(
            host=parsed.hostname,
            port=parsed.port or 5432,
            database_name="metatables_test_physical",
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
        from api.backend.contracts.table_contracts import normalize_table_contract
        from api.backend.integrations.postgresql_cascade_delete import drop_postgresql_tables
        from api.backend.integrations.postgresql_sql import (
            SQLExecutionError,
            execute_postgresql_sql,
        )
        from api.backend.integrations.postgresql_tables import create_physical_table
        created = create_physical_table(source=source, schema_name=schema, table_name='sql_rows',
            contract=normalize_table_contract({'physical': {}, 'columns': [
                {'name': 'uid', 'data_type': 'uuid', 'primary_key': True},
                {'name': 'value', 'data_type': 'int64'}, {'name': 'payload', 'data_type': 'json'},
                {'name': 'observed_at', 'data_type': 'datetime'}], 'indexes': [], 'foreign_keys': []},
                management_mode='platform_managed'))
        relation_name = f'"{schema}"."sql_rows"'
        inserted = execute_postgresql_sql(source=source, operation='insert',
            sql_text=f'INSERT INTO {relation_name} (value, payload, observed_at) VALUES (%(v)s, %(j)s::jsonb, %(t)s) RETURNING uid, payload',
            parameters={'v': 1, 'j': {'label': 'first'}, 't': '2026-09-28T10:00:00Z'},
            parameter_types={'t': 'datetime', 'j': 'jsonb'})
        assert inserted['rows'][0]['payload'] == {'label': 'first'}
        inserted_uid = inserted['rows'][0]['uid']
        execute_postgresql_sql(source=source, operation='upsert',
            sql_text=f'INSERT INTO {relation_name} (uid, value) VALUES (%(uid)s::uuid, %(v)s) ON CONFLICT (uid) DO UPDATE SET value=EXCLUDED.value',
            parameters={'uid': inserted_uid, 'v': 2})
        updated = execute_postgresql_sql(source=source, operation='update',
            sql_text=f'UPDATE {relation_name} SET value=3 RETURNING value')
        assert updated['rows'] == [{'value': 3}]
        page = execute_postgresql_sql(source=source, sql_text=f'SELECT value FROM {relation_name}', max_rows=1)
        assert page['rows'] == [{'value': 3}] and not page['truncated']
        assert execute_postgresql_sql(source=source, sql_text=f'SELECT value FROM {relation_name}', offset=1)['rows'] == []
        with pytest.raises(SQLExecutionError):
            execute_postgresql_sql(source=source, sql_text=f'WITH removed AS (DELETE FROM {relation_name} RETURNING value) SELECT * FROM removed')
        assert execute_postgresql_sql(source=source, sql_text=f'SELECT value FROM {relation_name}')['rows'] == [{'value': 3}]
        deleted = execute_postgresql_sql(source=source, operation='delete', sql_text=f'DELETE FROM {relation_name} RETURNING value')
        assert deleted['rows'] == [{'value': 3}]
        assert execute_postgresql_sql(source=source, sql_text='EXPLAIN SELECT 1', raw_query=True)['ok']
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL('CREATE VIEW {} AS SELECT * FROM {}').format(
                sql.Identifier(schema, 'dependent_view'), sql.Identifier(schema, 'sql_rows')))
        drop_postgresql_tables(source=source, tables=[(schema, 'sql_rows')])
        with admin, admin.cursor() as cursor:
            cursor.execute('SELECT to_regclass(%s)', (f'{schema}.dependent_view',))
            assert cursor.fetchone()[0] is None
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
