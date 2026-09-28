"""A catalog commit cannot prove a physical DataSource effect occurred."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError, TableRegistration
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.models import Base, MetaTable, PhysicalOperation
from api.backend.persistence.physical_operations import PhysicalOperationRepository


@pytest.fixture
def journal():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        organization_uid, environment_uid, data_source_uid = uuid4(), uuid4(), uuid4()
        table = CatalogRepository(session).register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=data_source_uid,
                physical_table_name="journal_test",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        session.commit()
        yield session, table.uid, organization_uid, environment_uid, data_source_uid
    engine.dispose()


def plan(repo, table_uid, organization_uid, environment_uid, *, key="one", kind="create_table"):
    return repo.plan(
        table_uid=table_uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        operation_kind=kind,
        idempotency_key=key,
    )


def test_idempotent_plan_and_applied_outcome_survive_table_delete(journal):
    session, table_uid, organization_uid, environment_uid, data_source_uid = journal
    repo = PhysicalOperationRepository(session)
    operation, created = plan(repo, table_uid, organization_uid, environment_uid)
    assert created and operation.status == "planned" and operation.attempt_count == 0
    same, created = plan(repo, table_uid, organization_uid, environment_uid)
    assert not created and same.uid == operation.uid
    with pytest.raises(CatalogInvariantError, match="bound"):
        plan(repo, table_uid, organization_uid, environment_uid, kind="drop_table")
    with pytest.raises(CatalogInvariantError):
        repo.record_applied(operation_uid=operation.uid)
    repo.start(operation_uid=operation.uid)
    assert operation.attempt_count == 1
    with pytest.raises(CatalogInvariantError):
        repo.start(operation_uid=operation.uid)
    assert repo.record_applied(operation_uid=operation.uid).status == "applied"
    assert repo.record_applied(operation_uid=operation.uid).status == "applied"
    session.delete(session.get(MetaTable, table_uid))
    session.commit()
    persisted = session.get(PhysicalOperation, operation.uid)
    assert persisted.meta_table_uid is None
    assert persisted.data_source_uid == data_source_uid
    assert persisted.status == "applied"


def test_unknown_outcome_requires_reconciliation_before_resolution(journal):
    session, table_uid, organization_uid, environment_uid, _ = journal
    repo = PhysicalOperationRepository(session)
    operation, _ = plan(repo, table_uid, organization_uid, environment_uid)
    repo.start(operation_uid=operation.uid)
    assert (
        repo.require_reconciliation(operation_uid=operation.uid).status == "reconciliation_required"
    )
    assert (
        repo.require_reconciliation(operation_uid=operation.uid).status == "reconciliation_required"
    )
    with pytest.raises(CatalogInvariantError):
        repo.start(operation_uid=operation.uid)
    with pytest.raises(CatalogInvariantError):
        repo.resolve_reconciliation(operation_uid=operation.uid, physical_effect_applied="false")
    resolved = repo.resolve_reconciliation(
        operation_uid=operation.uid, physical_effect_applied=False
    )
    assert resolved.status == "failed"
    assert resolved.safe_error_code == "effect_not_applied"


def test_definite_failure_requires_safe_code_and_no_blind_retry(journal):
    session, table_uid, organization_uid, environment_uid, _ = journal
    repo = PhysicalOperationRepository(session)
    operation, _ = plan(repo, table_uid, organization_uid, environment_uid)
    repo.start(operation_uid=operation.uid)
    with pytest.raises(CatalogInvariantError, match="machine code"):
        repo.record_failed(operation_uid=operation.uid, safe_error_code="password=secret")
    failed = repo.record_failed(
        operation_uid=operation.uid, safe_error_code="credential_unavailable"
    )
    assert failed.status == "failed"
    assert (
        repo.record_failed(
            operation_uid=operation.uid, safe_error_code="credential_unavailable"
        ).uid
        == operation.uid
    )
    with pytest.raises(CatalogInvariantError):
        repo.start(operation_uid=operation.uid)
    with pytest.raises(CatalogInvariantError):
        repo.record_failed(operation_uid=operation.uid, safe_error_code="another_error")


def test_wrong_scope_and_bad_key_rejected_before_plan(journal):
    session, table_uid, organization_uid, environment_uid, _ = journal
    repo = PhysicalOperationRepository(session)
    with pytest.raises(CatalogInvariantError):
        plan(repo, table_uid, uuid4(), environment_uid)
    with pytest.raises(CatalogInvariantError):
        plan(repo, table_uid, organization_uid, uuid4())
    with pytest.raises(CatalogInvariantError):
        plan(repo, table_uid, organization_uid, environment_uid, key=" ")
