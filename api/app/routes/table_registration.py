"""Registration, idempotent resolution and catalog-only Alembic reservation."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider, physical_introspector
from api.backend.contracts.table_contracts import ContractValidationError
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_introspection import PhysicalIntrospectionError
from api.backend.integrations.postgresql_tables import (
    PhysicalTableError,
    PhysicalTableOutcomeUnknown,
    create_physical_table,
)
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.operations.register_catalog import register_catalog_entry
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import MetaTable
from api.backend.persistence.physical_operations import PhysicalOperationRepository
from api.backend.persistence.table_response import project_meta_tables

router = APIRouter(tags=['MetaTables'])

class RegistrationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    data_source_uid: UUID
    management_mode: Literal['platform_managed', 'external_registered'] = 'platform_managed'
    table_contract: dict[str, Any]
    physical_schema: str | None = Field(default=None, max_length=128)
    physical_table_name: str | None = Field(default=None, max_length=63)
    identifier: str | None = Field(default=None, max_length=255)
    namespace: str | None = Field(default=None, max_length=255)
    description: str | None = None
    labels: list[str] = Field(default_factory=list, max_length=200)
    protect_from_deletion: bool = False
    schema_management: dict[str, Any] | None = None
    provisioning: dict[str, Any] | None = None
    introspect: bool = False
    time_index_name: str | None = None
    cadence: str | None = None
    partition_strategy: str = 'backend_default'
    code_repository_context: dict[str, Any] | None = None

class ReservationRequest(RegistrationRequest):
    is_alembic_managed: Literal[True]
    provisioning_status: Literal['reserved'] = 'reserved'
    migration_package: str = Field(min_length=1, max_length=128)
    migration_namespace: str = Field(min_length=1, max_length=255)
    migration_provider_key: str = Field(min_length=1, max_length=384)
    alembic_version_meta_table_uid: UUID | None = None
    alembic_revision: str | None = None
    contract_version: str | None = None
    introspection_snapshot: dict[str, Any] | None = None


def physical_creator():
    return create_physical_table


def _registration(payload, *, indexed, actor, session, sources, creator, introspector, reserve=False):
    raw = payload.model_dump(mode='json')
    if not actor.user_active:
        raise HTTPException(403, 'Inactive local application member.')
    if reserve:
        raw['schema_management'] = {'mode': 'alembic_managed', 'alembic': {
            'package': payload.migration_package, 'migration_namespace': payload.migration_namespace,
            'provider_key': payload.migration_provider_key}}
    schema_mode = (raw.get('schema_management') or {}).get('mode') or (
        'external_registered' if payload.management_mode == 'external_registered' else 'backend_managed')
    provision = raw.get('provisioning') or {}
    create = provision.get('create_table', schema_mode == 'backend_managed')
    if not isinstance(create, bool) or create != (schema_mode == 'backend_managed'):
        raise HTTPException(422, 'provisioning.create_table conflicts with schema ownership.')
    if reserve and payload.management_mode != 'platform_managed':
        raise HTTPException(422, 'Reservation requires platform management.')
    source = sources.get(payload.data_source_uid, organization_uid=actor.organization_uid, environment_uid=actor.environment_uid)
    if source.class_type == 'sqlite':
        from api.backend.integrations.sqlite_connection import normalize_schema
        from api.backend.integrations.sqlite_introspection import validate_sqlite_contract
        normalize_schema(payload.physical_schema)
        validate_sqlite_contract(raw['table_contract'])
        if create:
            raise DataSourceAdmissionError('sqlite_requires_alembic', 'SQLite managed tables require an Alembic provider.', status_code=409)
    for fk in raw['table_contract'].get('foreign_keys', []):
        target_uid = UUID(str(fk['target_meta_table_uid']))
        if not GrantRepository(session).may_access_table(table_uid=target_uid, actor=actor):
            raise HTTPException(404, 'Foreign-key target was not found.')
    result = register_catalog_entry(session=session, actor=actor, source=source, payload=raw,
                                    time_indexed=indexed, allow_new=True)
    table = result.table
    if reserve:
        table.alembic_revision = payload.alembic_revision
        root_uid = payload.alembic_version_meta_table_uid
        if root_uid is not None:
            root = session.get(MetaTable, root_uid)
            if (root is None or root.environment_uid != actor.environment_uid
                or root.data_source_uid != source.uid or root.alembic_version_meta_table_uid is not None
                or root.schema_management_mode != 'alembic_managed'
                or root.migration_provider_key != table.migration_provider_key
                or not GrantRepository(session).may_access_table(table_uid=root_uid, actor=actor, edit=True)):
                raise HTTPException(404, 'Alembic version table was not found.')
            if root_uid != table.uid:
                table.alembic_version_meta_table_uid = root_uid
        return result, source
    operation_uid = None
    if create and table.provisioning_status == 'reserved':
        repo = PhysicalOperationRepository(session)
        operation, _ = repo.plan(table_uid=table.uid, organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid, operation_kind='create_table',
            idempotency_key=f'register:{table.uid}', requested_by_user_uid=actor.user_uid)
        if operation.status == 'failed':
            repo.retry_failed(operation_uid=operation.uid)
        if operation.status != 'planned':
            raise HTTPException(409, 'Table creation requires reconciliation.')
        operation_uid = operation.uid
        session.commit()
        repo.start(operation_uid=operation_uid)
        session.commit()
        targets = {}
        for fk in table.table_contract.get('foreign_keys', []):
            target = session.get(MetaTable, UUID(fk['target_meta_table_uid']))
            targets[str(target.uid)] = (target.physical_schema or source.connection.default_schema, target.physical_table_name)
        try:
            creator(source=source, schema_name=table.physical_schema, table_name=table.physical_table_name,
                    contract=table.table_contract, management_mode=table.management_mode,
                    foreign_key_targets=targets, if_not_exists=bool(provision.get('if_not_exists', True)))
        except PhysicalTableOutcomeUnknown:
            session.rollback()
            repo.require_reconciliation(operation_uid=operation_uid)
            session.commit()
            raise
        except (PhysicalTableError, DataSourceAdmissionError, PhysicalConnectionUnavailable) as exc:
            session.rollback()
            repo.record_failed(operation_uid=operation_uid, safe_error_code=getattr(exc, 'code', 'data_source_unavailable'))
            session.commit()
            raise
    if create or payload.management_mode == 'external_registered' or payload.introspect:
        try:
            snapshot = introspector(source=source, physical_schema=table.physical_schema,
                                    physical_table_name=table.physical_table_name)
            table.introspection_snapshot = snapshot
            if create and operation_uid is not None:
                table.provisioning_status = 'active'
                PhysicalOperationRepository(session).record_applied(operation_uid=operation_uid)
        except Exception:
            if operation_uid:
                session.rollback()
                PhysicalOperationRepository(session).require_reconciliation(operation_uid=operation_uid)
                session.commit()
            raise
    return result, source


def _failure(session, exc):
    session.rollback()
    if isinstance(exc, DataSourceAdmissionError):
        raise HTTPException(exc.status_code, exc.code) from exc
    if isinstance(exc, (DataSourceIntegrationError, PhysicalConnectionUnavailable, PhysicalTableOutcomeUnknown, SQLAlchemyError)):
        raise HTTPException(503, 'Catalog or DataSource is unavailable.') from exc
    raise HTTPException(409 if isinstance(exc, (PhysicalTableError, PhysicalIntrospectionError)) else 422,
                        getattr(exc, 'code', str(exc))) from exc


def _register(payload, response, actor, session, sources, creator, introspector, *, indexed=False):
    try:
        result, source = _registration(payload, indexed=indexed, actor=actor, session=session,
            sources=sources, creator=creator, introspector=introspector)
        output = project_meta_tables(session, rows=(result.table,), actor=actor, sources={source.uid: source})[0]
        output['registration'] = {'created': result.created, 'matched_by': result.matched_by,
            'physical': {'schema_name': result.table.physical_schema, 'table_name': result.table.physical_table_name},
            'introspection_snapshot': result.table.introspection_snapshot, 'physical_table_recreated': False}
        session.commit()
    except (CatalogInvariantError, ContractValidationError, PhysicalTableError, PhysicalIntrospectionError,
            DataSourceAdmissionError, DataSourceIntegrationError, PhysicalConnectionUnavailable, SQLAlchemyError, ValueError) as exc:
        _failure(session, exc)
    response.status_code = 201 if result.created else 200
    return output

@router.post('/meta-tables/register/')
def register(payload: RegistrationRequest, response: Response, actor: TrustedActorFacts = Depends(trusted_actor_facts),
             session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
             creator=Depends(physical_creator), introspector=Depends(physical_introspector)):
    return _register(payload, response, actor, session, sources, creator, introspector)

@router.post('/time-index-meta-tables/register/')
@router.post('/time-index-meta-tables/get-or-create/')
def register_time_index(payload: RegistrationRequest, response: Response, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                        session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
                        creator=Depends(physical_creator), introspector=Depends(physical_introspector)):
    return _register(payload, response, actor, session, sources, creator, introspector, indexed=True)

@router.post('/meta-tables/', status_code=201)
@router.post('/time-index-meta-tables/', status_code=201)
def reserve_tables(payload: list[ReservationRequest] | ReservationRequest, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                   session: Session = Depends(catalog_session), sources=Depends(data_source_provider)):
    single = isinstance(payload, ReservationRequest)
    payload = [payload] if single else payload
    if not 1 <= len(payload) <= 200:
        raise HTTPException(422, 'Reserve between 1 and 200 tables.')
    try:
        results = []
        resolved_sources = {}
        for item in payload:
            indexed = bool(item.time_index_name or item.table_contract.get('table_kind') == 'time_indexed')
            result, _source = _registration(item, indexed=indexed, actor=actor, session=session,
                sources=sources, creator=None, introspector=None, reserve=True)
            results.append(result.table)
            resolved_sources[_source.uid] = _source
        output = project_meta_tables(session, rows=tuple(results), actor=actor, sources=resolved_sources)
        session.commit()
        return output[0] if single else output
    except (CatalogInvariantError, ContractValidationError, DataSourceAdmissionError,
            DataSourceIntegrationError, PhysicalConnectionUnavailable, SQLAlchemyError, ValueError) as exc:
        _failure(session, exc)
