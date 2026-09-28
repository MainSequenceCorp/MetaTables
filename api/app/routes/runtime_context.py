"""Authenticated, secret-free effective MetaTables scope and storage selection."""

import os
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from api.app.auth.boundary import trusted_actor_facts
from api.app.runtime import data_source_provider
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.local_workspace import source_descriptor
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

router = APIRouter(tags=["Runtime"])


@router.get("/runtime-context/")
def runtime_context(
    request: Request, response: Response, actor: TrustedActorFacts = Depends(trusted_actor_facts)
):
    state = request.app.state.runtime
    workspace = state.workspace
    try:
        uid = (
            workspace.data_source.uid
            if workspace
            else UUID(os.environ["METATABLES_DATA_SOURCE_UID"])
        )
        source = data_source_provider(state).get(
            uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
        )
    except (KeyError, ValueError, DataSourceIntegrationError) as exc:
        raise HTTPException(503, "Effective MetaTables DataSource is unavailable.") from exc
    if source.status != "AVAILABLE":
        raise HTTPException(503, "Effective MetaTables DataSource is unavailable.")
    dialect = "sqlite" if source.class_type == "sqlite" else "postgresql"
    response.headers["Cache-Control"] = "no-store"
    return {
        "scope_kind": actor.scope_kind,
        "scope_uid": str(actor.environment_uid),
        "organization_uid": str(actor.organization_uid),
        "organization_environment_uid": None if workspace else str(actor.environment_uid),
        "git_source": source_descriptor(workspace.source) if workspace else None,
        "dialect": dialect,
        "paramstyle": "named" if dialect == "sqlite" else "pyformat",
        "data_source": {
            "uid": str(source.uid),
            "class_type": source.class_type,
            "status": source.status,
            "display_name": source.display_name,
            "storage_access_mode": source.storage_access_mode,
            "organization_uid": str(actor.organization_uid),
            "organization_environment_uid": None if workspace else str(actor.environment_uid),
        },
        "default_schema": source.connection.default_schema,
        "capabilities": sorted(source.capabilities.enabled_capabilities),
    }
