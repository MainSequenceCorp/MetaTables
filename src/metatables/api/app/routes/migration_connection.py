"""Resolve the selected environment connection for application-owned migrations."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.app.routes.table_sql import authorized_table
from metatables.api.backend.backends.migration_connection import migration_connection_description
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIntrospectionError,
    provider_physical_storage,
)
from metatables.api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    require_data_source_access,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.operations.bootstrap_migrations import PROGRESS_TABLE, VERSION_TABLE
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import Base, MetaTable

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])

CATALOG_TABLES = frozenset(Base.metadata.tables) | {PROGRESS_TABLE, VERSION_TABLE}


def provider_storage_inspector():
    return provider_physical_storage


def provider_storage_problem(tables, storage) -> dict | None:
    """Refuse providers whose tables a pinned connection would hide or can't use (#50)."""
    misplaced = sorted(
        f"metatables.{row['table_name']}"
        for row in storage
        if row["schema_name"] == "metatables" and row["table_name"] not in CATALOG_TABLES
    )
    if misplaced:
        # A pinned connection would no longer see these and replay the provider's
        # history next to them; nothing is stamped, replayed or chosen for it.
        return {
            "code": "provider_tables_misplaced",
            "detail": "These provider tables are in the metatables catalog schema. An "
            "administrator must move or drop them before the provider migrates.",
            "tables": misplaced,
        }
    registered = {(item.physical_schema or "public", item.physical_table_name) for item in tables}
    unreachable = [
        row for row in storage
        if (row["schema_name"], row["table_name"]) in registered and not row["owner_reachable"]
    ]
    if unreachable:
        return {
            "code": "provider_tables_owner_unreachable",
            "detail": "These provider tables belong to a role the MetaTables login can't use. "
            "An administrator must move their ownership to mt_owner (REASSIGN OWNED) "
            "before the provider migrates.",
            "tables": [f"{row['schema_name']}.{row['table_name']}" for row in unreachable],
            "owners": sorted({row["owner"] for row in unreachable}),
        }
    return None


class MigrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["schema_migration"] = "schema_migration"
    package: str = ""
    migration_namespace: str = ""
    migration_provider_key: str = ""
    ttl_seconds: int = Field(default=900, ge=60, le=3600)
    code_repository_context: dict[str, Any] | None = None


@router.post("/{table_uid}/migration-connection/")
def migration_connection(
    table_uid: UUID,
    payload: MigrationRequest,
    request: Request,
    response: Response,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources=Depends(data_source_provider),
    inspect_storage=Depends(provider_storage_inspector),
):
    lock_catalog(session)
    table = authorized_table(session, actor, table_uid, action="tables.migrate", reserved_policy="reconcile")
    if (
        table.management_mode != "platform_managed"
        or table.schema_management_mode != "alembic_managed"
    ):
        raise HTTPException(409, "MetaTable is not Alembic managed.")
    for field, value in [
        ("migration_package", payload.package),
        ("migration_namespace", payload.migration_namespace),
        ("migration_provider_key", payload.migration_provider_key),
    ]:
        if value and value != getattr(table, field):
            raise HTTPException(409, "Migration provider identity does not match.")
    root_uid = table.alembic_version_meta_table_uid or table.uid
    tables = list(
        session.scalars(
            select(MetaTable).where(
                (MetaTable.uid == root_uid) | (MetaTable.alembic_version_meta_table_uid == root_uid)
            )
        )
    )
    if any(
        not GrantRepository(session).may_access_table(table_uid=item.uid, actor=actor, action="tables.migrate")
        for item in tables
    ):
        raise HTTPException(403, "Writer access is required for every provider catalog table.")
    try:
        source = sources.get(table.data_source_uid)
        require_data_source_access(source, access="write")
        storage = inspect_storage(
            source=source,
            table_names=sorted({item.physical_table_name for item in tables if item.physical_table_name}),
        )
        result = migration_connection_description(source)
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable, PhysicalIntrospectionError) as exc:
        raise HTTPException(503, "DataSource is unavailable.") from exc
    if (problem := provider_storage_problem(tables, storage)) is not None:
        raise HTTPException(409, problem)
    # Include removed provider models so finalization reconciles dropped tables.
    result["meta_table_uids"] = [str(item.uid) for item in tables if item.uid != root_uid]
    control = getattr(request.app.state, "runtime_control", None)
    if control is not None:
        result.update(control.hold_migration(actor.user_uid, request.app.state.runtime))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return result
