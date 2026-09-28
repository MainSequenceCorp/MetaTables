"""Two-database create flow, limited to disposable local test databases."""

from __future__ import annotations

import os
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from api.backend.domain.catalog_rules import TableRegistration
from api.backend.domain.data_source_rules import DataSourceCapabilities
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource
from api.backend.operations.create_table import create_catalog_table_physical
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import MetaTable, PhysicalOperation


def _local_url(name):
    url = os.environ.get(name)
    if not url:
        pytest.skip(f"{name} is not set")
    parsed = urlsplit(url)
    if parsed.hostname not in {"127.0.0.1", "localhost"}:
        pytest.fail(f"{name} must use a local host")
    return url, parsed


def test_authorized_create_commits_catalog_journal_and_separate_physical_table():
    catalog_url, catalog_parts = _local_url("METATABLES_TEST_CATALOG_URL")
    physical_url, physical_parts = _local_url("METATABLES_TEST_PHYSICAL_URL")
    if catalog_parts.path != "/metatables_test_catalog":
        pytest.fail("Catalog test URL must use metatables_test_catalog")
    if physical_parts.path != "/metatables_test_physical":
        pytest.fail("Physical test URL must use metatables_test_physical")
    schema_name = "mt_flow_" + uuid4().hex[:12]
    table_name = "mt_" + uuid4().hex[:20]
    actor = TrustedActorFacts(
        user_uid=uuid4(),
        organization_uid=uuid4(),
        environment_uid=uuid4(),
        user_active=True,
        active_team_uids=frozenset(),
    )
    source_uid = uuid4()
    source = RuntimeDataSource(
        uid=source_uid,
        organization_uid=actor.organization_uid,
        environment_uid=actor.environment_uid,
        class_type="postgresql",
        status="AVAILABLE",
        capabilities=DataSourceCapabilities(
            uid=source_uid,
            organization_uid=actor.organization_uid,
            storage_access_mode="read_write",
            default_schema="public",
            enabled_capabilities=frozenset(
                {"supports_postgresql_connection", "supports_table_ddl"}
            ),
        ),
        connection=ConnectionSettings(
            host=physical_parts.hostname,
            port=physical_parts.port or 5432,
            database_name="metatables_test_physical",
            database_user="postgres",
            password=physical_parts.password,
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        ),
    )

    class CurrentSource:
        def get(self, uid, *, organization_uid, environment_uid):
            assert (uid, organization_uid, environment_uid) == (
                source_uid,
                actor.organization_uid,
                actor.environment_uid,
            )
            return source

    engine = create_engine(make_url(catalog_url).set(drivername="postgresql+psycopg2"))
    factory = sessionmaker(engine, expire_on_commit=False)
    table_uid = None
    operation_uid = None
    try:
        with factory() as session, session.begin():
            table = CatalogRepository(session).register_table(
                TableRegistration(
                    organization_uid=actor.organization_uid,
                    environment_uid=actor.environment_uid,
                    data_source_uid=source_uid,
                    physical_table_name=table_name,
                    physical_schema=schema_name,
                    management_mode="platform_managed",
                    schema_management_mode="backend_managed",
                    provisioning_status="reserved",
                    table_contract={
                        "physical": {"schema": schema_name},
                        "columns": [
                            {"name": "id", "data_type": "uuid", "primary_key": True},
                            {"name": "value", "data_type": "float64"},
                        ],
                    },
                )
            )
            table_uid = table.uid
            GrantRepository(session).set_table_grant(
                table_uid=table_uid,
                organization_uid=actor.organization_uid,
                environment_uid=actor.environment_uid,
                principal_kind="user",
                principal_uid=actor.user_uid,
                can_view=True,
                can_edit=True,
            )
        outcome = create_catalog_table_physical(
            session_factory=factory,
            data_source_client=CurrentSource(),
            actor=actor,
            table_uid=table_uid,
            idempotency_key="test-create-" + table_name,
            authorize_operation=lambda _actor, _table: True,
        )
        operation_uid = outcome.operation_uid
        assert outcome.status == "applied"
        with factory() as session:
            assert session.get(PhysicalOperation, operation_uid).status == "applied"
            assert session.get(MetaTable, table_uid).provisioning_status == "active"
        with psycopg2.connect(physical_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass(%s)", (f"{schema_name}.{table_name}",))
                assert cursor.fetchone()[0] is not None
                cursor.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s AND column_name = 'id'",
                    (schema_name, table_name),
                )
                assert cursor.fetchone()[0] == "gen_random_uuid()"
    finally:
        with psycopg2.connect(physical_url) as connection:
            with connection.cursor() as cursor:
                from psycopg2 import sql

                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name))
                )
        with factory() as session, session.begin():
            if operation_uid:
                operation = session.get(PhysicalOperation, operation_uid)
                if operation:
                    session.delete(operation)
            if table_uid:
                table = session.get(MetaTable, table_uid)
                if table:
                    session.delete(table)
        engine.dispose()
