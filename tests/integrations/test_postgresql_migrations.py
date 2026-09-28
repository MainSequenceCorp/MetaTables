"""Migration login roles are exercised only in the isolated local database."""

from __future__ import annotations

import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from api.backend.domain.data_source_rules import DataSourceCapabilities
from api.backend.integrations.django_data_sources import ConnectionSettings, RuntimeDataSource
from api.backend.integrations.postgresql_migrations import (
    MigrationRoleError,
    issue_schema_migration_credential,
)


def _source(url: str | None = None):
    source_uid, organization_uid, environment_uid = uuid4(), uuid4(), uuid4()
    parsed = urlsplit(url) if url else None
    return RuntimeDataSource(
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
                {
                    "supports_postgresql_connection",
                    "supports_schema_migrations",
                }
            ),
        ),
        connection=ConnectionSettings(
            host=parsed.hostname if parsed else "127.0.0.1",
            port=(parsed.port or 5432) if parsed else 5432,
            database_name=parsed.path.lstrip("/") if parsed else "metatables_stage1_physical",
            database_user="postgres",
            password=parsed.password if parsed else "unused",
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        ),
    )


def test_scope_rejected_before_opening_connection(monkeypatch):
    source = _source()
    monkeypatch.setattr(
        "api.backend.integrations.postgresql_migrations.open_postgresql_connection",
        lambda *args, **kwargs: pytest.fail("connect should not run"),
    )
    with pytest.raises(MigrationRoleError) as captured:
        issue_schema_migration_credential(
            source=source,
            actor_user_uid=uuid4(),
            actor_organization_uid=uuid4(),
            environment_uid=source.environment_uid,
            schema_names=frozenset({"public"}),
        )
    assert captured.value.code == "data_source_scope_mismatch"


def test_local_postgres_issues_rotatable_login_and_owner_role():
    url = os.environ.get("METATABLES_TEST_PHYSICAL_URL")
    if not url:
        pytest.skip("METATABLES_TEST_PHYSICAL_URL is not set")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.path != "/metatables_stage1_physical"
    ):
        pytest.fail(
            "Migration role test is restricted to the local metatables_stage1_physical database"
        )
    source = _source(url)
    actor_uid = uuid4()
    schema_name = "mt_mig_test_" + uuid4().hex[:12]
    admin = psycopg2.connect(url)
    owner_role_name = None
    role_name = None
    try:
        credential = issue_schema_migration_credential(
            source=source,
            actor_user_uid=actor_uid,
            actor_organization_uid=source.organization_uid,
            environment_uid=source.environment_uid,
            schema_names=frozenset({schema_name}),
            ttl_seconds=45,
            package="test",
            migration_namespace="stage1",
        )
        owner_role_name = credential.owner_role_name
        role_name = credential.role_name
        assert credential.password not in repr(credential)
        assert 59 <= (credential.expires_at.timestamp() - time.time()) <= 61
        assert len(role_name) <= 63 and len(owner_role_name) <= 63
        migration_connection = psycopg2.connect(
            host=parsed.hostname,
            port=parsed.port or 5432,
            dbname="metatables_stage1_physical",
            user=role_name,
            password=credential.password,
            sslmode="disable",
        )
        with migration_connection:
            with migration_connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(owner_role_name)))
                cursor.execute(
                    sql.SQL("CREATE TABLE {} (id BIGINT)").format(
                        sql.Identifier(schema_name, "test_created_by_owner")
                    )
                )
        migration_connection.close()
        with admin.cursor() as cursor:
            cursor.execute(
                "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = %s::regclass",
                (f"{schema_name}.test_created_by_owner",),
            )
            assert cursor.fetchone()[0] == owner_role_name
        rotated = issue_schema_migration_credential(
            source=source,
            actor_user_uid=actor_uid,
            actor_organization_uid=source.organization_uid,
            environment_uid=source.environment_uid,
            schema_names=frozenset({schema_name}),
            ttl_seconds=120,
        )
        assert rotated.role_name == role_name
        assert rotated.password != credential.password
    finally:
        admin.rollback()
        with admin:
            with admin.cursor() as cursor:
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name))
                )
                if role_name and owner_role_name:
                    cursor.execute(
                        sql.SQL("DROP OWNED BY {}, {} CASCADE").format(
                            sql.Identifier(role_name), sql.Identifier(owner_role_name)
                        )
                    )
                    cursor.execute(
                        sql.SQL("DROP ROLE {}, {}").format(
                            sql.Identifier(role_name), sql.Identifier(owner_role_name)
                        )
                    )
        admin.close()
