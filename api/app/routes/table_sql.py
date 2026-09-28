"""Public SQL client actions with application-owned catalog grants."""
from __future__ import annotations

from typing import Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_sql import (
    SQLExecutionError,
    _normalize_server_generated_uuid_pk_defaults,
    execute_postgresql_sql,
)
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import MetaTable

router = APIRouter(prefix='/meta-tables', tags=['MetaTables'])

def sql_executor() -> Callable:
    return execute_postgresql_sql

def authorized_table(session, actor, uid, *, edit=False, reserved_policy='reject'):
    table = session.get(MetaTable, uid)
    if (table is None or table.organization_uid != actor.organization_uid
        or table.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(table_uid=uid, actor=actor, edit=edit)):
        raise HTTPException(404, 'MetaTable not found.')
    if table.provisioning_status != 'active' and reserved_policy != 'reconcile':
        raise HTTPException(409, 'MetaTable is reserved.')
    return table

class Statement(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sql: str = Field(min_length=1, max_length=1000000)
    parameters: dict[str, Any] | list[Any] = Field(default_factory=dict)
    parameter_types: dict[str, str] | None = None
    paramstyle: Literal['pyformat', 'named'] = 'pyformat'

class ScopedTable(BaseModel):
    model_config = ConfigDict(extra='forbid')
    meta_table_uid: UUID
    alias: str | None = None
    access: Literal['read', 'write'] = 'read'
    reserved_policy: Literal['reject', 'reconcile'] | None = None

class Scope(BaseModel):
    tables: list[ScopedTable] = Field(min_length=1, max_length=200)
    data_source_uid: UUID | None = None

class Limits(BaseModel):
    max_rows: int = Field(default=1000, ge=1, le=10000)
    offset: int = Field(default=0, ge=0)
    statement_timeout_ms: int = Field(default=15000, ge=1, le=60000)

class CompiledOperation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal['compiled-sql.v1'] = 'compiled-sql.v1'
    dialect: Literal['postgresql', 'sqlite'] = 'postgresql'
    operation: Literal['select', 'insert', 'update', 'delete', 'upsert']
    statement: Statement
    scope: Scope
    limits: Limits = Field(default_factory=Limits)

def _execute(executor, sources, actor, table, **kwargs):
    try:
        source = sources.get(table.data_source_uid, organization_uid=actor.organization_uid,
                             environment_uid=actor.environment_uid)
        dialect = kwargs.pop('dialect', None)
        paramstyle = kwargs.pop('paramstyle', None)
        expected = 'sqlite' if source.class_type == 'sqlite' else 'postgresql'
        if dialect is not None and (dialect != expected or paramstyle != ('named' if expected == 'sqlite' else 'pyformat')):
            raise HTTPException(409, 'Compiled SQL dialect does not match the selected DataSource.')
        return executor(source=source, **kwargs)
    except DataSourceAdmissionError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(503, 'DataSource is unavailable.') from exc
    except SQLExecutionError as exc:
        raise HTTPException(503 if exc.code.endswith('outcome_unknown') else 400, {'code': exc.code, 'detail': exc.detail}) from exc

@router.post('/execute-operation/')
def execute_operation(payload: CompiledOperation, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                      session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
                      executor=Depends(sql_executor)):
    tables = [authorized_table(session, actor, item.meta_table_uid,
                edit=item.access == 'write', reserved_policy=item.reserved_policy or 'reject')
              for item in payload.scope.tables]
    if len({table.data_source_uid for table in tables}) != 1:
        raise HTTPException(409, 'Operation scope has mixed DataSources.')
    if payload.scope.data_source_uid and payload.scope.data_source_uid != tables[0].data_source_uid:
        raise HTTPException(409, 'Execution DataSource differs from declared scope.')
    if payload.operation != 'select' and not any(item.access == 'write' for item in payload.scope.tables):
        raise HTTPException(403, 'Write operations require a write scope.')
    statement = payload.statement.sql
    if payload.dialect == 'postgresql' and payload.operation in {'insert', 'upsert'} and isinstance(payload.statement.parameters, dict):
        try:
            statement = _normalize_server_generated_uuid_pk_defaults(
                sql_text=statement, parameters=payload.statement.parameters, scoped_tables=tables)
        except SQLExecutionError as exc:
            raise HTTPException(400, exc.code) from exc
    result = _execute(executor, sources, actor, tables[0], operation=payload.operation,
                      sql_text=statement, parameters=payload.statement.parameters,
                      dialect=payload.dialect, paramstyle=payload.statement.paramstyle,
                      parameter_types=payload.statement.parameter_types, **payload.limits.model_dump())
    result['scope'] = {'meta_table_uids': [str(table.uid) for table in tables],
                       'data_source_uid': str(tables[0].data_source_uid)}
    return result

@router.post('/{table_uid}/run-query/')
def run_query(table_uid: UUID, sql: str = Body(...), actor: TrustedActorFacts = Depends(trusted_actor_facts),
              session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
              executor=Depends(sql_executor)):
    table = authorized_table(session, actor, table_uid)
    try:
        result = _execute(executor, sources, actor, table, sql_text=sql, operation='select', max_rows=14000, raw_query=True)
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        return {'ok': False, 'results': [], 'truncated': False, 'max_rows': 14000, 'row_count': 0,
                'error': {'kind': 'validation_error' if exc.detail.get('code') != 'compiled_sql_database_error' else 'database_error',
                          'message': exc.detail.get('detail'), 'retryable': False, 'sqlstate': None}}
    return {'ok': True, 'results': result['rows'], 'truncated': result['truncated'],
            'max_rows': 14000, 'row_count': len(result['rows']), 'error': None}
