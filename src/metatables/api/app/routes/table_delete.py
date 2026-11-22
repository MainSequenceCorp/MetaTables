"""Ordinary MetaTable deletion coordinated by the local physical-operation journal."""

from __future__ import annotations

import logging
from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalTableDeleteError,
    PhysicalTableDeleteOutcomeUnknown,
    drop_table,
)
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import MetaTable, MetaTableForeignKey, MetaTableGrant
from metatables.api.backend.persistence.physical_operations import PhysicalOperationRepository

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def physical_table_deleter() -> Callable[..., None]:
    return drop_table


def _journal_reconciliation(session: Session, operation_uid: UUID) -> None:
    try:
        PhysicalOperationRepository(session).require_reconciliation(operation_uid=operation_uid)
        session.commit()
    except SQLAlchemyError:
        logger.exception("Failed to record that the physical delete requires reconciliation")
        session.rollback()


@router.delete("/{table_uid}/", status_code=204)
def destroy_meta_table(
    table_uid: UUID,
    override_protection: bool = False,
    full_delete_selected: bool = False,
    full_delete_downstream_tables: bool = False,
    delete_with_no_table: bool = False,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_drop: Callable[..., None] = Depends(physical_table_deleter),
) -> Response:
    """Do not remove catalog state until a restrictive physical drop has committed."""
    # Compatibility switches do not alter ordinary deletion.
    # Cascade has its own explicit action.
    _ = (
        full_delete_selected,
        full_delete_downstream_tables,
        delete_with_no_table,
        override_protection,
    )
    lock_catalog(session)
    table = session.get(MetaTable, table_uid, with_for_update=True)
    if (
        table is None or not GrantRepository(session).may_access_table(table_uid=table_uid, actor=actor, action="tables.delete")
    ):
        raise HTTPException(status_code=404, detail="MetaTable not found.")
    if table.schema_management_mode == "alembic_managed":
        raise HTTPException(status_code=409, detail=(
            "Alembic-managed MetaTables are not deleted directly. Drop the table in a revision of its "
            "migration provider and upgrade, or call delete_with_cascade with confirm_cascade_delete=True "
            "and override_schema_management_protection=True, which also deletes the tables that reference it."
        ))
    if table.protect_from_deletion:
        raise HTTPException(status_code=409, detail="MetaTable is protected from deletion.")
    inbound = session.scalar(
        select(MetaTableForeignKey.uid).where(
            MetaTableForeignKey.target_table_uid == table_uid,
            MetaTableForeignKey.source_table_uid != table_uid,
        ).limit(1)
    )
    if inbound is not None:
        raise HTTPException(status_code=409, detail="MetaTable has inbound foreign-key references.")
    if table.management_mode == "external_registered":
        for grant in list(session.scalars(select(MetaTableGrant).where(MetaTableGrant.meta_table_uid == table_uid))):
            GrantRepository(session).revoke_table_grant(table_uid=table_uid, principal_kind=grant.principal_kind,
                principal_uid=grant.principal_uid, actor_user_uid=actor.user_uid)
        session.delete(table)
        session.commit()
        return Response(status_code=204)
    repository = PhysicalOperationRepository(session)
    try:
        operation, _created = repository.plan(
            table_uid=table_uid,
            operation_kind="drop_table",
            idempotency_key=f"delete:{table_uid}",
            requested_by_user_uid=actor.user_uid,
        )
        if operation.status == "failed":
            operation = repository.retry_failed(operation_uid=operation.uid)
        if operation.status != "planned":
            raise HTTPException(status_code=409, detail="Physical table deletion is already in progress.")
        operation_uid = operation.uid
        source_uid = table.data_source_uid
        physical_schema = table.physical_schema
        physical_table_name = table.physical_table_name
        session.commit()
        repository.start(operation_uid=operation_uid)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        source = sources.get(
            source_uid,
        )
        physical_drop(
            source=source,
            physical_schema=physical_schema,
            physical_table_name=physical_table_name,
        )
    except PhysicalTableDeleteOutcomeUnknown as exc:
        session.rollback()
        _journal_reconciliation(session, operation_uid)
        raise HTTPException(status_code=503, detail=exc.code) from exc
    except (PhysicalTableDeleteError, DataSourceIntegrationError, DataSourceAdmissionError,
            PhysicalConnectionUnavailable) as exc:
        session.rollback()
        safe_code = getattr(exc, "code", "data_source_unavailable")
        try:
            repository.record_failed(operation_uid=operation_uid, safe_error_code=safe_code)
            session.commit()
        except SQLAlchemyError:
            logger.exception("Failed to record the failed physical delete")
            session.rollback()
        status = exc.status_code if isinstance(exc, DataSourceAdmissionError) else 409
        if isinstance(exc, (DataSourceIntegrationError, PhysicalConnectionUnavailable)):
            status = 503
        raise HTTPException(status_code=status, detail=safe_code) from exc
    except Exception as exc:
        session.rollback()
        _journal_reconciliation(session, operation_uid)
        raise HTTPException(status_code=503, detail="Physical table deletion outcome is unknown.") from exc
    try:
        lock_catalog(session)
        current = session.get(MetaTable, table_uid, with_for_update=True)
        if (
            current is None or current.data_source_uid != source_uid or current.physical_schema != physical_schema or (current.physical_table_name != physical_table_name) or current.protect_from_deletion or (current.schema_management_mode == 'alembic_managed') or (session.scalar(select(MetaTableForeignKey.uid).where(MetaTableForeignKey.target_table_uid == table_uid, MetaTableForeignKey.source_table_uid != table_uid).limit(1)) is not None)
        ):
            raise CatalogInvariantError("Catalog binding or deletion protection changed after physical deletion")
        operation = repository.record_applied(operation_uid=operation_uid)
        operation.meta_table_uid = None
        GrantRepository(session).revoke_all_table_grants(table_uid, actor_user_uid=actor.user_uid)
        session.delete(current)
        session.commit()
    except (CatalogInvariantError, SQLAlchemyError) as exc:
        session.rollback()
        _journal_reconciliation(session, operation_uid)
        raise HTTPException(status_code=503, detail="Catalog reconciliation is required after physical deletion.") from exc
    return Response(status_code=204)
