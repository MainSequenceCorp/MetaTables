"""Registration, idempotent resolution and catalog-only Alembic reservation."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import (
    data_source_provider,
    physical_introspector,
)
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIntrospectionError,
    PhysicalTableError,
    PhysicalTableOutcomeUnknown,
    create_physical_table,
)
from metatables.api.backend.backends.timescale import TimescaleError, convert_time_index_table
from metatables.api.backend.contracts.storage_layouts import StorageLayoutValidationError
from metatables.api.backend.contracts.table_contracts import ContractValidationError
from metatables.api.backend.domain.catalog_rules import (
    CatalogAccessError,
    CatalogInvariantError,
    namespace_name,
)
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts, allowing
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.operations.namespaces import prepare_namespace
from metatables.api.backend.operations.register_catalog import register_catalog_entry
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable, TimeIndexTable
from metatables.api.backend.persistence.physical_operations import PhysicalOperationRepository
from metatables.api.backend.persistence.table_response import project_meta_tables

router = APIRouter(tags=['MetaTables'])

class RegistrationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    data_source_uid: UUID
    management_mode: Literal['platform_managed', 'external_registered'] = 'platform_managed'
    table_contract: dict[str, Any]
    physical_schema: str | None = Field(default=None, max_length=128)
    physical_table_name: str | None = Field(default=None, max_length=128)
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


def _prepare_namespace(session, actor, payload):
    if payload.management_mode == 'platform_managed' and (payload.namespace or '').strip():
        prepare_namespace(session, actor, source_uid=payload.data_source_uid, name=namespace_name(payload.namespace))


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
    source = sources.get(payload.data_source_uid)
    _prepare_namespace(session, actor, payload)
    from metatables.api.backend.backends.registry import backend_for
    # A managed table's schema is its namespace, which registration checks (ADR 0042).
    external_schema = None if payload.management_mode == 'platform_managed' else (
        payload.physical_schema or (raw['table_contract'].get('physical') or {}).get('schema'))
    backend_for(source).tables.validate_registration(
        schema=external_schema, contract=raw['table_contract'], create=create)
    for fk in raw['table_contract'].get('foreign_keys', []):
        target_uid = UUID(str(fk['target_meta_table_uid']))
        current = allowing(actor, lambda candidate: GrantRepository(session).may_access_table(
            table_uid=target_uid, actor=candidate, action="tables.get_data"))
        if current is None:
            raise HTTPException(404, 'Foreign-key target was not found.')
        actor = current
    result = register_catalog_entry(session=session, actor=actor, source=source, payload=raw,
                                    time_indexed=indexed, allow_new=True)
    table = result.table
    if reserve:
        table.alembic_revision = payload.alembic_revision
        root_uid = payload.alembic_version_meta_table_uid
        if root_uid is not None:
            root = session.get(MetaTable, root_uid)
            if (root is None or root.data_source_uid != source.uid or root.alembic_version_meta_table_uid is not None or (root.schema_management_mode != 'alembic_managed') or (root.migration_provider_key != table.migration_provider_key) or allowing(actor, lambda candidate: GrantRepository(session).may_access_table(table_uid=root_uid, actor=candidate, action="tables.migrate")) is None):
                raise HTTPException(404, 'Alembic version table was not found.')
            if root_uid != table.uid:
                table.alembic_version_meta_table_uid = root_uid
        return result, source
    operation_uid = None
    if create and table.provisioning_status == 'reserved':
        repo = PhysicalOperationRepository(session)
        operation, _ = repo.plan(table_uid=table.uid, operation_kind='create_table',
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
            if indexed:
                convert_time_index_table(source, table, session.get(TimeIndexTable, table.uid))
        except PhysicalTableOutcomeUnknown:
            session.rollback()
            repo.require_reconciliation(operation_uid=operation_uid)
            session.commit()
            raise
        except (PhysicalTableError, DataSourceAdmissionError, PhysicalConnectionUnavailable, TimescaleError) as exc:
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


def _failure(session, exc, *, item=None):
    session.rollback()
    cause = exc
    if isinstance(exc, HTTPException):
        status, detail, cause = exc.status_code, exc.detail, exc.__cause__
    elif isinstance(exc, CatalogAccessError):
        status, detail = 403, exc.detail
    elif isinstance(exc, DataSourceAdmissionError):
        # Contract rejections name the offending column or index, as contract validation does.
        status = exc.status_code
        detail = exc.code if exc.field == "data_source" else {"code": exc.code, "field": exc.field, "message": str(exc)}
    elif isinstance(exc, (DataSourceIntegrationError, PhysicalConnectionUnavailable, PhysicalTableOutcomeUnknown, SQLAlchemyError)):
        raise HTTPException(503, 'Catalog or DataSource is unavailable.') from exc
    else:
        status = 409 if isinstance(exc, (PhysicalTableError, PhysicalIntrospectionError, TimescaleError)) else 422
        detail = exc.errors if isinstance(exc, StorageLayoutValidationError) else getattr(exc, 'code', str(exc))
    if item is not None:
        # A bulk rejection names the table it rejects; nothing in the request is reserved.
        position, request = item
        detail = {'item': position, 'identifier': request.identifier,
                  'physical_table_name': request.physical_table_name
                  or (request.table_contract.get('physical') or {}).get('table_name'),
                  'detail': detail}
    raise HTTPException(status, detail) from cause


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
    current = None
    try:
        results = []
        resolved_sources = {}
        for position, item in enumerate(payload):
            current = (position, item)
            _prepare_namespace(session, actor, item)
        for position, item in enumerate(payload):
            current = (position, item)
            indexed = bool(item.time_index_name or item.table_contract.get('table_kind') == 'time_indexed')
            result, _source = _registration(item, indexed=indexed, actor=actor, session=session,
                sources=sources, creator=None, introspector=None, reserve=True)
            results.append(result.table)
            resolved_sources[_source.uid] = _source
        current = None
        output = project_meta_tables(session, rows=tuple(results), actor=actor, sources=resolved_sources)
        session.commit()
        return output[0] if single else output
    except HTTPException as exc:
        if single or current is None:
            raise
        _failure(session, exc, item=current)
    except (CatalogInvariantError, ContractValidationError, DataSourceAdmissionError,
            DataSourceIntegrationError, PhysicalConnectionUnavailable, SQLAlchemyError, ValueError) as exc:
        _failure(session, exc, item=None if single else current)
