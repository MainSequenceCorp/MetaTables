"""Direct database migration connections are disabled by the security boundary."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_sql import authorized_table
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.locking import lock_catalog

router = APIRouter(prefix='/meta-tables', tags=['MetaTables'])


class MigrationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    purpose: Literal['schema_migration'] = 'schema_migration'
    package: str = ''
    migration_namespace: str = ''
    migration_provider_key: str = ''
    ttl_seconds: int = Field(default=900, ge=60, le=3600)
    code_repository_context: dict[str, Any] | None = None


@router.post('/{table_uid}/migration-connection/', responses={409: {
    'description': 'Direct connections are disabled pending API-mediated migrations.'}})
def migration_connection(table_uid: UUID, payload: MigrationRequest,
                         actor: TrustedActorFacts = Depends(trusted_actor_facts),
                         session: Session = Depends(catalog_session)):
    lock_catalog(session)
    authorized_table(session, actor, table_uid, edit=True, reserved_policy='reconcile')
    # No role issuance, Secret lookup, SQLite path, DSN, or local-mode exception.
    raise HTTPException(409, {
        'code': 'direct_migration_connections_disabled',
        'detail': 'Application-table migrations require API-mediated execution, which is not available yet. Direct database connections are disabled.',
    })
