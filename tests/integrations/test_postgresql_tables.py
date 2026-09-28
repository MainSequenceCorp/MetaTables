"""Physical DDL verified against a disposable local physical database."""

from __future__ import annotations

import os
from contextlib import contextmanager
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from api.backend.contracts.table_contracts import normalize_table_contract
from api.backend.domain.data_source_rules import DataSourceAdmissionError, DataSourceCapabilities
from api.backend.integrations.postgresql_tables import (
    PhysicalTableError,
    PhysicalTableOutcomeUnknown,
    create_physical_table,
)
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource


def _source(
    *,
    host="127.0.0.1",
    port=5435,
    database_name="metatables_test_physical",
    password="unused",
    mode="read_write",
):
    uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    return RuntimeDataSource(
        uid=uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        class_type="postgresql",
        status="AVAILABLE",
        capabilities=DataSourceCapabilities(
            uid=uid,
            organization_uid=organization_uid,
            storage_access_mode=mode,
            default_schema="public",
            enabled_capabilities=frozenset(
                {"supports_postgresql_connection", "supports_table_ddl"}
            ),
        ),
        connection=ConnectionSettings(
            host=host,
            port=port,
            database_name=database_name,
            database_user="postgres",
            password=password,
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        ),
    )


def _contract(*, with_index=True):
    return normalize_table_contract(
        {
            "columns": [
                {"name": "id", "data_type": "uuid", "primary_key": True},
                {"name": "observed_at", "data_type": "datetime", "nullable": False},
                {"name": "value", "data_type": "float64"},
            ],
            "indexes": (
                [{"name": "test_storage_observed_at_idx", "columns": ["observed_at"]}]
                if with_index
                else []
            ),
        },
        management_mode="platform_managed",
    )


def test_rejects_read_only_before_connect(monkeypatch):
    monkeypatch.setattr(
        "api.backend.integrations.postgresql_tables.open_postgresql_connection",
        lambda *args, **kwargs: pytest.fail("connect should not run"),
    )
    with pytest.raises(DataSourceAdmissionError, match="read-only"):
        create_physical_table(
            source=_source(mode="read_only"),
            schema_name="test_storage",
            table_name="test_table",
            contract=_contract(),
        )


def test_rejects_unsupported_expression_and_server_default_before_connect(monkeypatch):
    monkeypatch.setattr(
        "api.backend.integrations.postgresql_tables.open_postgresql_connection",
        lambda *args, **kwargs: pytest.fail("connect should not run"),
    )
    contract = _contract()
    contract["indexes"] = [{"expression": "lower(value)"}]
    with pytest.raises(PhysicalTableError) as captured:
        create_physical_table(
            source=_source(),
            schema_name="test_storage",
            table_name="test_table",
            contract=contract,
        )
    assert captured.value.code == "unsupported_index_expression"
    contract = _contract()
    contract["columns"][0]["server_default"] = "secret_function()"
    with pytest.raises(PhysicalTableError) as captured:
        create_physical_table(
            source=_source(),
            schema_name="test_storage",
            table_name="test_table",
            contract=contract,
        )
    assert captured.value.code == "unsupported_server_default"


def test_commit_error_requires_reconciliation_and_does_not_expose_driver_text(monkeypatch):
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _statement):
            pass

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            raise psycopg2.OperationalError("secret-password may be in the server error")

    @contextmanager
    def fake_open(*_, **__):
        yield FakeConnection()

    monkeypatch.setattr(
        "api.backend.integrations.postgresql_tables.open_postgresql_connection", fake_open
    )
    with pytest.raises(PhysicalTableOutcomeUnknown) as captured:
        create_physical_table(
            source=_source(),
            schema_name="test_storage",
            table_name="test_table",
            contract=_contract(),
        )
    assert captured.value.code == "physical_table_outcome_unknown"
    assert "secret-password" not in str(captured.value)


def test_local_postgres_creates_columns_index_and_foreign_key_without_touching_existing_tables():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.path != "/metatables_test_physical"
    ):
        pytest.fail(
            "Physical DDL test is restricted to the local metatables_test_physical database"
        )
    schema_name = "mt_test_" + uuid4().hex[:12]
    source = _source(
        host=parsed.hostname,
        port=parsed.port or 5432,
        database_name=parsed.path.lstrip("/"),
        password=parsed.password,
    )
    admin = psycopg2.connect(url)
    try:
        parent = _contract(with_index=False)
        create_physical_table(
            source=source,
            schema_name=schema_name,
            table_name="parent",
            contract=parent,
            if_not_exists=False,
        )
        child = _contract()
        child["columns"].append({"name": "parent_id", "data_type": "uuid", "nullable": False})
        child["foreign_keys"] = [
            {
                "name": "test_storage_parent_fk",
                "source_columns": ["parent_id"],
                "target_meta_table_uid": "parent-uid",
                "target_columns": ["id"],
                "on_delete": "restrict",
            }
        ]
        result = create_physical_table(
            source=source,
            schema_name=schema_name,
            table_name="child",
            contract=child,
            foreign_key_targets={"parent-uid": (schema_name, "parent")},
            if_not_exists=False,
        )
        assert result["index_count"] == 1
        with admin.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", (f"{schema_name}.child",))
            assert cursor.fetchone()[0] is not None
            cursor.execute(
                "SELECT column_name, data_type, column_default FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = 'child' ORDER BY ordinal_position",
                (schema_name,),
            )
            columns = {name: (data_type, default) for name, data_type, default in cursor.fetchall()}
            assert columns["id"] == ("uuid", "gen_random_uuid()")
            assert columns["observed_at"][0] == "timestamp with time zone"
            cursor.execute(
                "SELECT count(*) FROM pg_indexes WHERE schemaname = %s AND indexname = 'test_storage_observed_at_idx'",
                (schema_name,),
            )
            assert cursor.fetchone()[0] == 1
            cursor.execute(
                "SELECT count(*) FROM information_schema.table_constraints "
                "WHERE table_schema = %s AND table_name = 'child' AND constraint_name = 'test_storage_parent_fk'",
                (schema_name,),
            )
            assert cursor.fetchone()[0] == 1
    finally:
        admin.rollback()
        with admin:
            with admin.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name))
                )
        admin.close()
