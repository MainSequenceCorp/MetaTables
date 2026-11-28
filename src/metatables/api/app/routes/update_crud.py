"""Inherited catalog lookups for updates, details and run history."""
import os
from datetime import datetime
from typing import Literal
from urllib.parse import urljoin
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_response import project_table_response
from metatables.api.app.routes.update_runs import GraphPlan, _run_payload
from metatables.api.app.tracing import TRACE_ID, current_trace_id
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence import run_graphs
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.labels import LabelRepository
from metatables.api.backend.persistence.memberships import in_any_namespace, in_namespace_where
from metatables.api.backend.persistence.models import (
    MetaTable,
    UpdateDetails,
    UpdateInvocation,
    UpdateInvocationHead,
    UpdateNode,
    UpdateRun,
)
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.contracts.update_configuration import validate_canonical_configuration

router = APIRouter(tags=['TimeIndexTableUpdates'])

def admitted_update(session, actor, uid, *, action="tables.get"):
    node = session.scalar(select(UpdateNode).join(MetaTable, MetaTable.uid == UpdateNode.output_table_uid)
        .where(UpdateNode.uid == uid, GrantRepository.table_access_predicate(actor, action)))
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

def page_records(request, session, statement, serialize, *, limit=None, offset=None):
    try:
        limit = int(request.query_params.get('limit', 100)) if limit is None else limit
        offset = int(request.query_params.get('offset', 0)) if offset is None else offset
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


@router.get('/meta-tables/{table_uid}/updates', tags=['MetaTables'])
@router.get('/meta-tables/{table_uid}/updates/', include_in_schema=False)
@router.get('/time-index-meta-tables/{table_uid}/updates', tags=['TimeIndexMetaTables'])
@router.get('/time-index-meta-tables/{table_uid}/updates/', include_in_schema=False)
def list_table_updates(
    table_uid: UUID,
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    limit: int = Query(25, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List the visible time-index table's producers for its Updates tab."""
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    if table is None or table.kind != 'time_index':
        raise HTTPException(404, 'TimeIndexMetaTable not found.')
    statement = (
        select(UpdateNode)
        .join(MetaTable, MetaTable.uid == UpdateNode.output_table_uid)
        .where(UpdateNode.output_table_uid == table_uid, GrantRepository.table_access_predicate(actor))
        .order_by(UpdateNode.uid)
    )

    def serialize(rows):
        # The branch declared at first registration, on this route only: released clients
        # parse the shared projection with extra="forbid" (issue #89).
        return [{**payload, 'code_repository_branch_uid':
                 str(row.code_repository_branch_uid) if row.code_repository_branch_uid else None}
                for row, payload in zip(rows, update_payloads(request, session, actor, rows), strict=True)]

    return page_records(request, session, statement, serialize, limit=limit, offset=offset)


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
            # The output table matches when it is in such a namespace; it can be in several.
            if key.endswith('__isnull'):
                statement = statement.where(~in_any_namespace() if value.lower()=='true' else in_any_namespace())
            elif key.endswith('__contains'):
                statement = statement.where(in_namespace_where(
                    lambda namespace: namespace.name.contains(value, autoescape=True)))
            elif key.endswith('__in'):
                statement = statement.where(in_namespace_where(
                    lambda namespace: namespace.name.in_(value.split(','))))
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

def _trace_filter(value):
    """A platform trace id to filter runs by: 32 lowercase hexadecimal characters (ADR 0034)."""
    if not TRACE_ID.fullmatch(value):
        raise HTTPException(422, 'trace_id must be 32 lowercase hexadecimal characters.')
    return value


@router.get('/table-update-runs/')
def list_runs(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session),
              outcome: Literal['unfinished', 'succeeded', 'failed'] | None = None,
              start_time: datetime | None = None, end_time: datetime | None = None):
    statement = select(UpdateRun).join(UpdateNode, UpdateNode.uid == UpdateRun.update_uid).join(
        MetaTable, MetaTable.uid == UpdateNode.output_table_uid).where(GrantRepository.table_access_predicate(actor))
    for key in request.query_params:
        if key in {'limit','offset','code_repository_branch_uid','outcome','start_time','end_time'}:
            continue
        if key == 'trace_id':
            statement = statement.where(UpdateRun.trace_id == _trace_filter(request.query_params[key]))
            continue
        column = {'uid': UpdateRun.uid, 'table_update_uid': UpdateRun.update_uid,
                  'output_table_uid': UpdateNode.output_table_uid,
                  'time_index_table_update_uid': UpdateRun.update_uid}.get(key)
        if column is None:
            raise HTTPException(422, 'Unknown run filter.')
        try:
            uid = UUID(request.query_params[key])
        except ValueError as exc:
            raise HTTPException(422, 'Invalid run filter UID.') from exc
        statement = statement.where(column == uid)
    _require_interval(start_time, end_time)
    if outcome == 'unfinished':
        statement = statement.where(UpdateRun.ended_at.is_(None))
    elif outcome:
        statement = statement.where(UpdateRun.ended_at.is_not(None), UpdateRun.error_on_update == (outcome == 'failed'))
    if start_time:
        statement = statement.where(UpdateRun.started_at >= start_time)
    if end_time:
        statement = statement.where(UpdateRun.started_at < end_time)

    def serialize(rows):
        result = []
        for row in rows:
            item = _run_payload(row)
            label, item['invocation_head'] = _saved_node(session, row)
            update = session.get(UpdateNode, row.update_uid)
            item['updater_label'] = label or run_graphs.updater_label(update)
            # A label is the updater's class: the hash tells two of one class apart.
            item['update_hash'] = update.update_hash
            result.append(item)
        return result
    return page_records(request, session, statement.order_by(UpdateRun.started_at.desc(), UpdateRun.uid.desc()), serialize)

@router.get('/table-update-runs/{run_uid}/')
def get_run(run_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    run = session.get(UpdateRun, run_uid)
    if run is None:
        raise HTTPException(404, 'Run not found.')
    update = admitted_update(session, actor, run.update_uid)
    result = _run_payload(run)
    label, result['invocation_head'] = _saved_node(session, run)
    result['updater_label'] = label or run_graphs.updater_label(update)
    result['update_hash'] = update.update_hash
    return result


def _saved_node(session, run):
    """The updater's label as its invocation saved it, and whether it is one of its heads."""
    invocation = session.get(UpdateInvocation, run.invocation_uid) if run.invocation_uid else None
    if invocation is None:
        return None, False
    key = f'update:{run.update_uid}'
    saved = next((node for node in invocation.snapshot['nodes'] if node['id'] == key), None)
    return (saved['label'] if saved else None), key in invocation.snapshot['head_ids']


def _require_interval(start_time, end_time):
    if any(value is not None and value.tzinfo is None for value in (start_time, end_time)):
        raise HTTPException(422, 'Time filters require a timezone.')
    if start_time and end_time and start_time >= end_time:
        raise HTTPException(422, 'end_time must follow start_time.')


@router.get('/update-invocations/')
def list_invocations(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                     session: Session = Depends(catalog_session), head_update_uid: UUID | None = None,
                     outcome: Literal['unfinished', 'succeeded', 'failed'] | None = None,
                     start_time: datetime | None = None, end_time: datetime | None = None,
                     trace_id: str | None = None):
    """Runs, newest first: one row per invocation with its heads (ADR 0031).

    A caller sees an invocation when they can read the table of at least one head.
    """
    if set(request.query_params) - {'limit', 'offset', 'head_update_uid', 'outcome', 'start_time', 'end_time',
                                    'trace_id'}:
        raise HTTPException(422, 'Unknown invocation filter.')
    _require_interval(start_time, end_time)
    statement = select(UpdateInvocation).where(run_graphs.head_predicate(actor))
    if trace_id is not None:
        statement = statement.where(UpdateInvocation.trace_id == _trace_filter(trace_id))
    if head_update_uid is not None:
        statement = statement.where(select(UpdateInvocationHead.invocation_uid).where(
            UpdateInvocationHead.invocation_uid == UpdateInvocation.uid,
            UpdateInvocationHead.update_uid == head_update_uid).exists())
    if outcome == 'unfinished':
        statement = statement.where(UpdateInvocation.ended_at.is_(None))
    elif outcome:
        statement = statement.where(UpdateInvocation.ended_at.is_not(None),
                                    UpdateInvocation.failed == (outcome == 'failed'))
    if start_time:
        statement = statement.where(UpdateInvocation.started_at >= start_time)
    if end_time:
        statement = statement.where(UpdateInvocation.started_at < end_time)

    def serialize(rows):
        grants = GrantRepository(session)
        result = []
        for row in rows:
            saved = {node['id']: node for node in row.snapshot['nodes']}
            heads = [{'update_uid': saved[head]['uid'], 'label': saved[head]['label'],
                      'update_hash': saved[head]['update_hash'],
                      'state': row.node_states[head]['state'], 'run_uid': row.node_states[head]['run_uid']}
                     for head in row.snapshot['head_ids']
                     if grants.may_access_table(table_uid=UUID(saved[head]['output_table_uid']), actor=actor)]
            result.append({'uid': str(row.uid), **run_graphs.invocation_summary(row), 'heads': heads,
                           'head_count': len(row.snapshot['head_ids']), 'node_count': len(row.node_states)})
        return result
    return page_records(request, session,
                        statement.order_by(UpdateInvocation.started_at.desc(), UpdateInvocation.uid.desc()), serialize)


class OpenInvocationRequest(BaseModel):
    """A plan whose nodes will be started by other processes (ADR 0032)."""
    model_config = ConfigDict(extra='forbid')
    # Chosen by the caller, so a repeated request opens nothing twice.
    invocation_uid: UUID
    graph_plan: GraphPlan
    execution_uid: str = Field(min_length=1, max_length=255)
    job_run_uid: UUID | None = None
    node_runner_user_uid: UUID | None = None


@router.post('/update-invocations/', status_code=201)
def open_invocation(payload: OpenInvocationRequest, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                    session: Session = Depends(catalog_session)):
    """Open an invocation from a plan and start no node (ADR 0032).

    An in-process run opens its invocation with its first node's start. A run whose
    nodes execute in Job runs opens it here, because no node start comes from the
    process that holds the plan, and names the user that may start the nodes.
    """
    from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
    from metatables.api.backend.persistence.locking import lock_catalog
    lock_catalog(session)
    try:
        invocation = session.get(UpdateInvocation, payload.invocation_uid)
        if invocation is not None:
            if (invocation.started_by_user_uid != actor.user_uid or invocation.execution_uid != payload.execution_uid
                    or invocation.node_runner_user_uid != payload.node_runner_user_uid):
                raise CatalogInvariantError('Invocation identity was already used for a different request')
        else:
            snapshot = run_graphs.build_snapshot(session, actor, payload.graph_plan.model_dump(mode='json'))
            invocation = run_graphs.create_invocation(
                session, actor, snapshot, execution_uid=payload.execution_uid, trace_id=current_trace_id(),
                job_run_uid=payload.job_run_uid,
                uid=payload.invocation_uid, node_runner_user_uid=payload.node_runner_user_uid)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return {'uid': str(invocation.uid), **run_graphs.invocation_summary(invocation)}


@router.get('/update-invocations/{invocation_uid}/graph/')
def get_invocation_graph(invocation_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                         session: Session = Depends(catalog_session)):
    """The whole graph of an invocation, with no run selected."""
    result = run_graphs.read_graph(session, actor, invocation_uid) if session.get(UpdateInvocation, invocation_uid) else None
    if result is None:
        raise HTTPException(404, 'Invocation not found.')
    return result


@router.patch('/update-invocations/{invocation_uid}/close/')
def close_invocation(invocation_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                     session: Session = Depends(catalog_session)):
    """End an invocation whose runner stopped with nodes left; only its starter may."""
    from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
    from metatables.api.backend.persistence.locking import lock_row, lock_shared_catalog
    # Its own row, as its nodes' starts and ends lock it (MetaTables #167).
    lock_shared_catalog(session)
    invocation = lock_row(session, UpdateInvocation, invocation_uid)
    if invocation is None or invocation.started_by_user_uid != actor.user_uid:
        raise HTTPException(404, 'Invocation not found.')
    try:
        run_graphs.close_invocation(session, invocation)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return {'uid': str(invocation.uid), **run_graphs.invocation_summary(invocation)}


@router.delete('/time-index-table-updates/{update_uid}/', status_code=204)
def delete_update(update_uid: UUID, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                  session: Session = Depends(catalog_session)):
    from metatables.api.backend.persistence.locking import lock_catalog
    lock_catalog(session)
    node = admitted_update(session, actor, update_uid, action="tables.operate_updaters")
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
    from metatables.api.backend.persistence.locking import lock_catalog
    lock_catalog(session)
    node = admitted_update(session, actor, update_uid, action="tables.operate_updaters")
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
