"""Inherited catalog lookups for updates, details and run history."""
import os
from urllib.parse import urljoin
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_response import project_table_response
from api.app.routes.update_runs import _run_payload
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.labels import LabelRepository
from api.backend.persistence.models import (
    MetaTable,
    Namespace,
    UpdateDetails,
    UpdateNode,
    UpdateRun,
)
from metatables.update_configuration_contract import validate_canonical_configuration

router = APIRouter(tags=['TimeIndexTableUpdates'])

def admitted_update(session, actor, uid, *, edit=False):
    node = session.scalar(select(UpdateNode).join(MetaTable, MetaTable.uid == UpdateNode.output_table_uid)
        .where(UpdateNode.uid == uid, GrantRepository.table_access_predicate(actor, edit=edit)))
    if node is None:
        raise HTTPException(404, 'TimeIndexTableUpdate not found.')
    return node

def details_payload(row):
    if row is None:
        return None
    return {'uid': str(row.update_uid), 'table_update_uid': str(row.update_uid),
        'active_update': row.active_update, 'update_pid': row.update_pid,
        'error_on_last_update': row.error_on_last_update, 'last_update': row.last_update,
        'update_statistics': row.update_statistics, 'active_update_status': row.active_update_status,
        'update_priority': row.update_priority,
        'last_updated_by_user_uid': str(row.last_updated_by_user_uid) if row.last_updated_by_user_uid else None}

def source_code_url(reference):
    base = os.getenv('METATABLES_SOURCE_CODE_BASE_URL')
    return urljoin(base.rstrip('/') + '/', reference) if base and reference else reference


def update_payloads(request, session, actor, rows):
    if not rows:
        return []
    table_ids = {row.output_table_uid for row in rows}
    tables = tuple(session.scalars(select(MetaTable).where(MetaTable.uid.in_(table_ids))))
    outputs = {UUID(row['uid']): row for row in project_table_response(request, session, rows=tables, actor=actor)}
    details = {row.update_uid: row for row in session.scalars(select(UpdateDetails).where(UpdateDetails.update_uid.in_([row.uid for row in rows])))}
    labels = LabelRepository(session)
    return [{'uid': str(row.uid), 'update_hash': row.update_hash,
        'build_configuration': row.build_configuration, 'table_updater_source_code_git_hash': row.table_updater_source_code_git_hash,
        'table_updater_source_code': source_code_url(row.table_updater_source_code_ref),
        'ogm_dependencies_linked': row.ogm_dependencies_linked,
        'output_table': outputs[row.output_table_uid], 'update_details': details_payload(details.get(row.uid)),
        'labels': [label.name for label in labels.list_for_target(kind='update_node', target_uid=row.uid, )]}
        for row in rows]

def page_records(request, session, statement, serialize):
    try:
        limit = int(request.query_params.get('limit', 100))
        offset = int(request.query_params.get('offset', 0))
    except ValueError as exc:
        raise HTTPException(422, 'Invalid page bounds.') from exc
    if not 1 <= limit <= 500 or offset < 0:
        raise HTTPException(422, 'Invalid page bounds.')
    count = session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    rows = tuple(session.scalars(statement.limit(limit).offset(offset)))
    return {'count': count,
            'next': str(request.url.include_query_params(offset=offset+limit, limit=limit)) if offset+len(rows)<count else None,
            'previous': str(request.url.include_query_params(offset=max(0,offset-limit), limit=limit)) if offset else None,
            'results': serialize(rows)}

@router.get('/time-index-table-updates/')
def list_updates(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    statement = select(UpdateNode).join(MetaTable, MetaTable.uid == UpdateNode.output_table_uid).where(GrantRepository.table_access_predicate(actor))
    exact = {'uid': UpdateNode.uid, 'update_hash': UpdateNode.update_hash, 'output_table__uid': UpdateNode.output_table_uid,
             'output_table__data_source__uid': MetaTable.data_source_uid}
    controls = {'limit','offset','search','include_relations_detail','code_repository_branch_uid','current_code_repository_branch_uid'}
    term = request.query_params.get('search', '').strip()
    if term:
        conditions = [func.lower(column).contains(term.lower(), autoescape=True) for column in (
            UpdateNode.update_hash, UpdateNode.table_updater_source_code_git_hash,
            MetaTable.identifier, MetaTable.physical_table_name)]
        try:
            uid = UUID(term)
            conditions.extend((UpdateNode.uid == uid, MetaTable.uid == uid))
        except ValueError:
            pass
        statement = statement.where(or_(*conditions))
    for key, value in request.query_params.items():
        if key in controls:
            continue
        base = key.removesuffix('__in')
        if base in exact:
            column = exact[base]
            try:
                values = value.split(',')
                if base != 'update_hash':
                    values = [UUID(item) for item in values]
            except ValueError as exc:
                raise HTTPException(422, 'Invalid UID filter.') from exc
            statement = statement.where(column.in_(values) if key.endswith('__in') else column == values[0])
        elif key.startswith('output_table__namespace'):
            statement = statement.outerjoin(Namespace, Namespace.uid == MetaTable.namespace_uid)
            if key.endswith('__isnull'):
                statement = statement.where(MetaTable.namespace_uid.is_(None) if value.lower()=='true' else MetaTable.namespace_uid.is_not(None))
            elif key.endswith('__contains'):
                statement = statement.where(Namespace.name.contains(value, autoescape=True))
            elif key.endswith('__in'):
                statement = statement.where(Namespace.name.in_(value.split(',')))
            else:
                raise HTTPException(422, 'Unsupported namespace filter.')
        else:
            raise HTTPException(422, f'Unknown update filter: {key}')
    return page_records(request, session, statement.order_by(UpdateNode.uid), lambda rows: update_payloads(request, session, actor, rows))

@router.get('/time-index-table-updates/{update_uid}/')
def get_update(update_uid: UUID, request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    return update_payloads(request, session, actor, (admitted_update(session, actor, update_uid),))[0]

@router.get('/time-index-table-update-details/{update_uid}/')
def get_details(update_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    node = admitted_update(session, actor, update_uid)
    result = details_payload(session.get(UpdateDetails, node.uid))
    if result is None:
        raise HTTPException(404, 'Update details not found.')
    return result

@router.get('/table-update-runs/')
def list_runs(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    statement = select(UpdateRun).join(UpdateNode, UpdateNode.uid == UpdateRun.update_uid).join(
        MetaTable, MetaTable.uid == UpdateNode.output_table_uid).where(GrantRepository.table_access_predicate(actor))
    for key in request.query_params:
        if key in {'limit','offset','code_repository_branch_uid'}:
            continue
        column = {'uid': UpdateRun.uid, 'table_update_uid': UpdateRun.update_uid,
                  'time_index_table_update_uid': UpdateRun.update_uid}.get(key)
        if column is None:
            raise HTTPException(422, 'Unknown run filter.')
        try:
            uid = UUID(request.query_params[key])
        except ValueError as exc:
            raise HTTPException(422, 'Invalid run filter UID.') from exc
        statement = statement.where(column == uid)
    return page_records(request, session, statement.order_by(UpdateRun.started_at.desc()), lambda rows: [_run_payload(row) for row in rows])

@router.get('/table-update-runs/{run_uid}/')
def get_run(run_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    run = session.get(UpdateRun, run_uid)
    if run is None:
        raise HTTPException(404, 'Run not found.')
    admitted_update(session, actor, run.update_uid)
    return _run_payload(run)


@router.delete('/time-index-table-updates/{update_uid}/', status_code=204)
def delete_update(update_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                  session: Session = Depends(catalog_session)):
    from api.backend.persistence.locking import lock_catalog
    lock_catalog(session)
    node = admitted_update(session, actor, update_uid, edit=True)
    details = session.get(UpdateDetails, node.uid)
    if details is not None and details.active_update:
        raise HTTPException(409, 'Update execution is active.')
    # The existing catalog foreign keys cascade runs and both dependency link types.
    # MetaTable and the physical DataSource are not deletion targets.
    session.delete(node)
    session.commit()
    return Response(status_code=204)


class UpdatePatchRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    update_hash: str | None = Field(default=None, min_length=1, max_length=63)
    build_configuration: dict | None = None
    table_updater_source_code_git_hash: str | None = Field(default=None, max_length=255)
    table_updater_source_code: str | None = Field(default=None, max_length=1024)
    ogm_dependencies_linked: StrictBool | None = None


@router.patch('/time-index-table-updates/{update_uid}/')
def patch_update(update_uid: UUID, payload: UpdatePatchRequest, request: Request,
                 actor: TrustedActorFacts = Depends(trusted_actor_facts),
                 session: Session = Depends(catalog_session)):
    from api.backend.persistence.locking import lock_catalog
    lock_catalog(session)
    node = admitted_update(session, actor, update_uid, edit=True)
    values = payload.model_dump(exclude_unset=True)
    for name in ('update_hash', 'build_configuration', 'ogm_dependencies_linked'):
        if name in values and values[name] is None:
            raise HTTPException(422, f'{name} cannot be null.')
    if 'build_configuration' in values:
        try:
            validate_canonical_configuration(values['build_configuration'])
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
    for name, value in values.items():
        setattr(node, 'table_updater_source_code_ref' if name == 'table_updater_source_code' else name, value)
    try:
        session.flush()
        result = update_payloads(request, session, actor, (node,))[0]
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, 'Update identity already exists for this output table.') from exc
    return result
