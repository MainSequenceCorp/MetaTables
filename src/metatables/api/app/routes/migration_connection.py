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
from metatables.api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    require_data_source_access,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import MetaTable

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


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
):
    lock_catalog(session)
    table = authorized_table(session, actor, table_uid, edit=True, reserved_policy="reconcile")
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
        not GrantRepository(session).may_access_table(table_uid=item.uid, actor=actor, edit=True)
        for item in tables
    ):
        raise HTTPException(403, "Writer access is required for every provider catalog table.")
    try:
        source = sources.get(table.data_source_uid)
        require_data_source_access(source, access="write")
        result = migration_connection_description(source)
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except DataSourceIntegrationError as exc:
        raise HTTPException(503, "DataSource is unavailable.") from exc
    # Include removed provider models so finalization reconciles dropped tables.
    result["meta_table_uids"] = [str(item.uid) for item in tables if item.uid != root_uid]
    control = getattr(request.app.state, "runtime_control", None)
    if control is not None:
        result.update(control.hold_migration(actor.user_uid, request.app.state.runtime))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return result
