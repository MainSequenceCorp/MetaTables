"""Short-lived migration connection for a locally editable catalog table."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.app.routes.table_sql import authorized_table
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_migrations import (
    MigrationRoleError,
    issue_schema_migration_credential,
)
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

router = APIRouter(prefix='/meta-tables', tags=['MetaTables'])
class MigrationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    purpose: Literal['schema_migration'] = 'schema_migration'
    package: str = ''
    migration_namespace: str = ''
    migration_provider_key: str = ''
    ttl_seconds: int = Field(default=900, ge=60, le=3600)
    code_repository_context: dict[str, Any] | None = None

def migration_issuer():
    return issue_schema_migration_credential

@router.post('/{table_uid}/migration-connection/')
def migration_connection(table_uid: UUID, payload: MigrationRequest, response: Response,
                         actor: TrustedActorFacts = Depends(trusted_actor_facts),
                         session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
                         issuer=Depends(migration_issuer)):
    table = authorized_table(session, actor, table_uid, edit=True, reserved_policy='reconcile')
    if table.management_mode != 'platform_managed' or table.schema_management_mode != 'alembic_managed':
        raise HTTPException(409, 'MetaTable is not Alembic managed.')
    for field, value in [('migration_package', payload.package), ('migration_namespace', payload.migration_namespace),
                         ('migration_provider_key', payload.migration_provider_key)]:
        if value and value != getattr(table, field):
            raise HTTPException(409, 'Migration provider identity does not match.')
    try:
        source = sources.get(table.data_source_uid, organization_uid=actor.organization_uid, environment_uid=actor.environment_uid)
        source.capabilities.require_operation(operation='schema_migration', access='write', capability='supports_schema_migrations')
        if source.class_type == 'sqlite':
            from api.backend.integrations.sqlite_connection import normalize_schema
            normalize_schema(table.physical_schema)
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Pragma'] = 'no-cache'
            uri = URL.create('sqlite', database=str(source.connection.path))
            return {'ok': True, 'data_source_uid': str(source.uid), 'dialect': 'sqlite',
                    'credential_kind': 'local_workspace_migration', 'role_name': None,
                    'owner_role_name': None, 'expires_at': None,
                    'uri': uri.render_as_string(hide_password=False), 'tls': {}}
        credential = issuer(source=source, actor_user_uid=actor.user_uid,
                            actor_organization_uid=actor.organization_uid, environment_uid=actor.environment_uid,
                            schema_names=frozenset({table.physical_schema or source.connection.default_schema}),
                            ttl_seconds=payload.ttl_seconds, package=table.migration_package,
                            migration_namespace=table.migration_namespace)
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(503, 'DataSource is unavailable.') from exc
    except MigrationRoleError as exc:
        raise HTTPException(503 if exc.code.endswith('unknown') else 409, exc.code) from exc
    uri = URL.create('postgresql+psycopg2', username=credential.role_name, password=credential.password,
                     host=source.connection.host, port=source.connection.port, database=credential.database_name,
                     query={'sslmode': source.connection.ssl_mode, 'application_name': credential.application_name})
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    return {'ok': True, 'data_source_uid': str(table.data_source_uid), 'dialect': 'postgresql',
            'credential_kind': 'user_scoped_schema_migration', 'role_name': credential.role_name,
            'owner_role_name': credential.owner_role_name, 'expires_at': credential.expires_at,
            'uri': uri.render_as_string(hide_password=False),
            'tls': {'ca_certificate': source.connection.tls_ca_certificate,
                    'client_certificate': source.connection.tls_client_certificate,
                    'client_key': source.connection.tls_client_key}}
