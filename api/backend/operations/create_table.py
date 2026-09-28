"""Coordinate one authorized catalog table creation with external PostgreSQL DDL."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_tables import (
    PhysicalTableError,
    PhysicalTableOutcomeUnknown,
    create_physical_table,
)
from api.backend.integrations.runtime_data_sources import (
    DataSourceIntegrationError,
    RuntimeDataSource,
)
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable, MetaTableForeignKey, PhysicalOperation
from api.backend.persistence.physical_operations import PhysicalOperationRepository


@dataclass(frozen=True)
class CreateTableOutcome:
    operation_uid: UUID
    status: str


def create_catalog_table_physical(
    *,
    session_factory: sessionmaker[Session],
    data_source_client: DataSourceProvider,
    actor: TrustedActorFacts,
    table_uid: UUID,
    idempotency_key: str,
    authorize_operation: Callable[[TrustedActorFacts, MetaTable], bool],
    physical_create: Callable[..., dict] = create_physical_table,
) -> CreateTableOutcome:
    """Execute backend-managed creation after two local authorization gates.

    The caller must supply current trusted actor facts and the application's
    operation rule. A local edit grant is also required. A crash after physical
    commit leaves a `running` journal row for explicit reconciliation.
    """
    with session_factory() as session, session.begin():
        lock_environment(session, actor.environment_uid)
        table = session.get(MetaTable, table_uid)
        if (
            table is None
            or table.organization_uid != actor.organization_uid
            or table.environment_uid != actor.environment_uid
        ):
            raise CatalogInvariantError("MetaTable does not exist in the actor Environment")
        if not GrantRepository(session).may_access_table(
            table_uid=table_uid, actor=actor, edit=True
        ) or not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable create operation is not authorized")
        if (
            table.management_mode != "platform_managed"
            or table.schema_management_mode != "backend_managed"
            or table.provisioning_status not in ("reserved", "active")
            or not table.table_contract.get("columns")
        ):
            raise CatalogInvariantError("MetaTable is not eligible for backend-managed creation")
        conflicting_operation = session.scalar(
            select(PhysicalOperation.uid)
            .where(
                PhysicalOperation.meta_table_uid == table_uid,
                PhysicalOperation.idempotency_key != idempotency_key,
                PhysicalOperation.status.in_(("planned", "running", "reconciliation_required")),
            )
            .limit(1)
        )
        if conflicting_operation is not None:
            raise CatalogInvariantError(
                "Another physical operation on this MetaTable is unresolved"
            )
        target_rows = session.scalars(
            select(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid == table_uid)
        ).all()
        targets = {}
        for foreign_key in target_rows:
            target = session.get(MetaTable, foreign_key.target_table_uid)
            if (
                target is None
                or target.organization_uid != table.organization_uid
                or target.data_source_uid != table.data_source_uid
                or target.provisioning_status != "active"
            ):
                raise CatalogInvariantError("Foreign-key target is unavailable in this DataSource")
            targets[str(target.uid)] = (target.physical_schema, target.physical_table_name)
        repository = PhysicalOperationRepository(session)
        operation, _created = repository.plan(
            table_uid=table_uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
            operation_kind="create_table",
            idempotency_key=idempotency_key,
            requested_by_user_uid=actor.user_uid,
        )
        operation_uid = operation.uid
        existing_status = operation.status
        source_uid = table.data_source_uid
        physical_schema = table.physical_schema
        physical_table_name = table.physical_table_name
        contract = dict(table.table_contract)
        was_reserved = table.provisioning_status == "reserved"

    if existing_status != "planned":
        return CreateTableOutcome(operation_uid=operation_uid, status=existing_status)

    with session_factory() as session, session.begin():
        PhysicalOperationRepository(session).start(operation_uid=operation_uid)

    try:
        source = data_source_client.get(
            source_uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
        )
        resolved_targets = {
            uid: (schema or source.connection.default_schema, name)
            for uid, (schema, name) in targets.items()
        }
        physical_create(
            source=source,
            schema_name=physical_schema or None,
            table_name=physical_table_name,
            contract=contract,
            management_mode="platform_managed",
            foreign_key_targets=resolved_targets,
            if_not_exists=not was_reserved,
        )
    except PhysicalTableOutcomeUnknown:
        with session_factory() as session, session.begin():
            PhysicalOperationRepository(session).require_reconciliation(operation_uid=operation_uid)
        raise
    except (
        DataSourceIntegrationError,
        DataSourceAdmissionError,
        PhysicalConnectionUnavailable,
        PhysicalTableError,
    ) as exc:
        safe_error_code = getattr(exc, "code", str(exc))
        with session_factory() as session, session.begin():
            PhysicalOperationRepository(session).record_failed(
                operation_uid=operation_uid, safe_error_code=safe_error_code
            )
        raise
    except Exception:
        with session_factory() as session, session.begin():
            PhysicalOperationRepository(session).require_reconciliation(operation_uid=operation_uid)
        raise

    with session_factory() as session, session.begin():
        lock_environment(session, actor.environment_uid)
        table = session.get(MetaTable, table_uid, with_for_update=True)
        if (
            table is None
            or table.organization_uid != actor.organization_uid
            or table.environment_uid != actor.environment_uid
            or table.data_source_uid != source_uid
            or table.physical_schema != physical_schema
            or table.physical_table_name != physical_table_name
        ):
            PhysicalOperationRepository(session).require_reconciliation(
                operation_uid=operation_uid
            )
            status = "reconciliation_required"
        else:
            table.provisioning_status = "active"
            PhysicalOperationRepository(session).record_applied(operation_uid=operation_uid)
            status = "applied"
    return CreateTableOutcome(operation_uid=operation_uid, status=status)
