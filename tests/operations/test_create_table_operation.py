from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.domain.data_source_rules import DataSourceCapabilities
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.postgresql_tables import PhysicalTableOutcomeUnknown
from api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    DataSourceIntegrationError,
    RuntimeDataSource,
)
from api.backend.operations.create_table import create_catalog_table_physical
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, MetaTable, PhysicalOperation


@pytest.fixture
def context():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    actor = TrustedActorFacts(
        user_uid=uuid4(),
        organization_uid=uuid4(),
        environment_uid=uuid4(),
        user_active=True,
        active_team_uids=frozenset(),
    )
    source_uid = uuid4()
    with factory() as session, session.begin():
        table = CatalogRepository(session).register_table(
            TableRegistration(
                organization_uid=actor.organization_uid,
                environment_uid=actor.environment_uid,
                data_source_uid=source_uid,
                physical_table_name="mt_create_test",
                physical_schema="test_storage",
                management_mode="platform_managed",
                schema_management_mode="backend_managed",
                provisioning_status="reserved",
                table_contract={
                    "physical": {"schema": "test_storage"},
                    "columns": [{"name": "id", "data_type": "uuid", "primary_key": True}],
                },
            )
        )
        GrantRepository(session).set_table_grant(
            table_uid=table.uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
            principal_kind="user",
            principal_uid=actor.user_uid,
            can_view=True,
            can_edit=True,
        )
        table_uid = table.uid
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
            host="127.0.0.1",
            port=5435,
            database_name="metatables_test_catalog",
            database_user="postgres",
            password="unused",
            ssl_mode="disable",
            default_schema="public",
            default_charset=None,
            connection_timezone=None,
            tls_ca_certificate=None,
            tls_client_certificate=None,
            tls_client_key=None,
        ),
    )

    class SourceClient:
        calls = 0

        def get(self, uid, *, organization_uid, environment_uid):
            self.calls += 1
            assert (uid, organization_uid, environment_uid) == (
                source_uid,
                actor.organization_uid,
                actor.environment_uid,
            )
            return source

    client = SourceClient()
    yield factory, actor, table_uid, client
    engine.dispose()


def _run(context, *, key="create-one", physical_create, actor=None, authorize=None):
    factory, original_actor, table_uid, client = context
    return create_catalog_table_physical(
        session_factory=factory,
        data_source_client=client,
        actor=actor or original_actor,
        table_uid=table_uid,
        idempotency_key=key,
        authorize_operation=authorize or (lambda _actor, _table: True),
        physical_create=physical_create,
    )


def test_success_and_idempotent_repeat(context):
    calls = []

    def physical_create(**kwargs):
        calls.append(kwargs)
        return {"created_or_already_exists": True}

    outcome = _run(context, physical_create=physical_create)
    assert outcome.status == "applied"
    assert len(calls) == 1
    assert calls[0]["table_name"] == "mt_create_test"
    assert calls[0]["if_not_exists"] is False
    factory, _actor, table_uid, _client = context
    with factory() as session:
        assert session.get(MetaTable, table_uid).provisioning_status == "active"
    again = _run(context, physical_create=physical_create)
    assert again == outcome
    assert len(calls) == 1


def test_local_grant_and_operation_rule_both_required(context):
    factory, actor, table_uid, client = context
    with pytest.raises(CatalogInvariantError, match="authorized"):
        _run(
            context,
            physical_create=lambda **_: pytest.fail("physical call"),
            authorize=lambda *_: False,
        )
    with pytest.raises(CatalogInvariantError, match="authorized"):
        _run(
            context,
            physical_create=lambda **_: pytest.fail("physical call"),
            actor=TrustedActorFacts(
                user_uid=uuid4(),
                organization_uid=actor.organization_uid,
                environment_uid=actor.environment_uid,
                user_active=True,
                active_team_uids=frozenset(),
            ),
        )
    with factory() as session:
        assert session.query(PhysicalOperation).count() == 0
    assert client.calls == 0


def test_definite_source_failure_records_failed_and_does_not_retry(context):
    factory, actor, table_uid, client = context

    def unavailable(*_, **__):
        client.calls += 1
        raise DataSourceIntegrationError("data_source_not_available")

    client.get = unavailable
    with pytest.raises(DataSourceIntegrationError):
        _run(context, physical_create=lambda **_: pytest.fail("physical call"))
    with factory() as session:
        operation = session.query(PhysicalOperation).one()
        assert operation.status == "failed"
        assert operation.safe_error_code == "data_source_not_available"
        assert session.get(MetaTable, table_uid).provisioning_status == "reserved"
    outcome = _run(context, physical_create=lambda **_: pytest.fail("physical call"))
    assert outcome.status == "failed"
    assert client.calls == 1


def test_unknown_commit_requires_reconciliation_and_blocks_new_key(context):
    factory, actor, table_uid, client = context

    def unknown(**_):
        raise PhysicalTableOutcomeUnknown()

    with pytest.raises(PhysicalTableOutcomeUnknown):
        _run(context, physical_create=unknown)
    with factory() as session:
        assert session.query(PhysicalOperation).one().status == "reconciliation_required"
    with pytest.raises(CatalogInvariantError, match="unresolved"):
        _run(context, key="another-key", physical_create=unknown)
    assert _run(context, physical_create=unknown).status == "reconciliation_required"
