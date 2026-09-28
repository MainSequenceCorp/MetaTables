"""Confirmed dependency deletion; every affected object needs a local edit grant."""
from collections import defaultdict
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.postgresql_cascade_delete import drop_postgresql_tables
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_table_delete import (
    PhysicalTableDeleteError,
    PhysicalTableDeleteOutcomeUnknown,
)
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import (
    EnvironmentPolicy,
    MetaTable,
    MetaTableForeignKey,
    Namespace,
)
from api.backend.persistence.physical_operations import PhysicalOperationRepository

router = APIRouter(prefix='/meta-tables', tags=['MetaTables'])
class CascadeRequest(BaseModel):
    confirm_cascade_delete: Literal[True]
    delete_referencing_meta_tables: bool = True
    delete_referencing_time_index_meta_tables: bool = True
    override_schema_management_protection: bool = False

def cascade_deleter():
    return drop_postgresql_tables

def _plan(session, actor, root_uid, payload):
    planned = {root_uid}
    while True:
        related = set(session.scalars(select(MetaTableForeignKey.source_table_uid).where(
            MetaTableForeignKey.target_table_uid.in_(planned))))
        related.update(session.scalars(select(MetaTable.uid).where(
            MetaTable.alembic_version_meta_table_uid.in_(planned))))
        remaining = related - planned
        if not remaining:
            break
        planned.update(remaining)
    rows = tuple(session.scalars(select(MetaTable).where(MetaTable.uid.in_(planned)).with_for_update()))
    if len(rows) != len(planned):
        raise HTTPException(404, 'MetaTable not found.')
    policy = session.get(EnvironmentPolicy, actor.environment_uid)
    for row in rows:
        if (row.organization_uid != actor.organization_uid or row.environment_uid != actor.environment_uid
            or not GrantRepository(session).may_access_table(table_uid=row.uid, actor=actor, edit=True)):
            raise HTTPException(404, 'An affected MetaTable was not found.')
        if row.uid != root_uid and not (payload.delete_referencing_time_index_meta_tables if row.kind == 'time_index'
                                       else payload.delete_referencing_meta_tables):
            raise HTTPException(409, 'Deletion is blocked by a retained referencing table.')
        alembic = row.schema_management_mode == 'alembic_managed'
        if alembic and not payload.override_schema_management_protection:
            raise HTTPException(409, 'Alembic protection requires explicit override.')
        if (policy and policy.protect_meta_tables_from_deletion) or (row.protect_from_deletion and not alembic):
            raise HTTPException(409, 'An affected MetaTable is protected from deletion.')
    return rows

@router.post('/{table_uid}/delete-with-cascade/')
def delete_with_cascade(table_uid: UUID, payload: CascadeRequest,
                        actor: TrustedActorFacts = Depends(trusted_actor_facts),
                        session: Session = Depends(catalog_session), sources=Depends(data_source_provider),
                        physical_drop=Depends(cascade_deleter)):
    lock_environment(session, actor.environment_uid)
    rows = _plan(session, actor, table_uid, payload)
    groups = defaultdict(list)
    snapshots = {}
    results, time_results = [], []
    repo = PhysicalOperationRepository(session)
    operation_uids = {}
    for row in rows:
        snapshots[row.uid] = (row.data_source_uid, row.physical_schema, row.physical_table_name, row.management_mode,
                             row.protect_from_deletion, row.schema_management_mode)
        owned = row.management_mode == 'platform_managed'
        results.append({'meta_table_uid': str(row.uid), 'physical_schema': row.physical_schema,
            'physical_table_name': row.physical_table_name, 'management_mode': row.management_mode,
            'physical_table_drop_scheduled': owned, 'physical_table_drop_cascade': owned,
            'schema_management_protection_overridden': row.schema_management_mode == 'alembic_managed'})
        if row.kind == 'time_index':
            namespace = session.get(Namespace, row.namespace_uid) if row.namespace_uid else None
            time_results.append({'type': 'meta_table', 'table_kind': 'time_indexed', 'time_indexed': True,
                'uid': str(row.uid), 'identifier': row.identifier, 'namespace': namespace.name if namespace else None,
                'physical_schema': row.physical_schema, 'physical_table_name': row.physical_table_name})
        if owned:
            operation, _ = repo.plan(table_uid=row.uid, organization_uid=actor.organization_uid,
                environment_uid=actor.environment_uid, operation_kind='drop_table',
                idempotency_key=f'cascade:{table_uid}:{row.uid}', requested_by_user_uid=actor.user_uid)
            if operation.status == 'failed':
                repo.retry_failed(operation_uid=operation.uid)
            if operation.status != 'planned':
                raise HTTPException(409, 'Deletion requires reconciliation.')
            operation_uids[row.uid] = operation.uid
            groups[row.data_source_uid].append(row.uid)
    session.commit()
    applied = set()
    for source_uid, uids in groups.items():
        for uid in uids:
            repo.start(operation_uid=operation_uids[uid])
        session.commit()
        try:
            source = sources.get(source_uid, organization_uid=actor.organization_uid, environment_uid=actor.environment_uid)
            physical_drop(source=source, tables=[(snapshots[uid][1], snapshots[uid][2]) for uid in uids])
        except Exception as exc:
            session.rollback()
            definite = isinstance(exc, (DataSourceIntegrationError, DataSourceAdmissionError,
                                       PhysicalConnectionUnavailable, PhysicalTableDeleteError)) and not isinstance(exc, PhysicalTableDeleteOutcomeUnknown)
            for uid in uids:
                if definite:
                    repo.record_failed(operation_uid=operation_uids[uid], safe_error_code=getattr(exc, 'code', 'physical_delete_failed'))
                else:
                    repo.require_reconciliation(operation_uid=operation_uids[uid])
            for uid in applied:
                repo.require_reconciliation(operation_uid=operation_uids[uid])
            session.commit()
            raise HTTPException(503 if not definite or applied else 409, 'Cascade deletion did not complete; catalog retained.') from exc
        applied.update(uids)
    try:
        lock_environment(session, actor.environment_uid)
        session.expire_all()
        current = _plan(session, actor, table_uid, payload)
        if {row.uid for row in current} != set(snapshots) or any(
            snapshots[row.uid] != (row.data_source_uid, row.physical_schema, row.physical_table_name, row.management_mode,
                                  row.protect_from_deletion, row.schema_management_mode) for row in current):
            raise HTTPException(503, 'Catalog changed during deletion; reconciliation required.')
        for uid in applied:
            operation = repo.record_applied(operation_uid=operation_uids[uid])
            operation.meta_table_uid = None
        session.execute(delete(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid.in_(snapshots)))
        # Remove provider pointers before deleting their roots in the same catalog transaction.
        for row in current:
            row.alembic_version_meta_table_uid = None
        session.flush()
        for row in current:
            session.delete(row)
        session.commit()
    except (HTTPException, SQLAlchemyError) as exc:
        session.rollback()
        for uid in applied:
            repo.require_reconciliation(operation_uid=operation_uids[uid])
        session.commit()
        raise HTTPException(503, 'Physical deletion committed; catalog reconciliation required.') from exc
    return {'ok': True, 'action': 'delete_with_cascade', 'root_meta_table_uid': str(table_uid),
            'deleted_meta_tables': results, 'deleted_time_index_meta_tables': time_results,
            'deleted_meta_table_count': len(results), 'deleted_time_index_meta_table_count': len(time_results), 'blocking_edges': []}
