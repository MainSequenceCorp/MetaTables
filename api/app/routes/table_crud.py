"""Inherited public client list, filter and retrieval through local grants."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.column_search import _query_filters
from api.app.routes.table_response import project_table_response
from api.app.routes.table_sql import authorized_table
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.table_body_filter import filter_visible_tables

router = APIRouter(tags=['MetaTables'])

@router.get('/meta-tables/')
@router.get('/time-index-meta-tables/')
def list_tables(request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                session: Session = Depends(catalog_session)):
    filters = _query_filters(request)
    if request.query_params.get('q'):
        filters['q'] = request.query_params['q']
    filters.setdefault('limit', 100)
    if request.url.path.startswith('/time-index-meta-tables'):
        filters['time_indexed'] = True
    filters.setdefault('organization_environment_uid', str(actor.environment_uid))
    if str(filters['organization_environment_uid']) != str(actor.environment_uid):
        raise HTTPException(404, 'Environment not found.')
    try:
        page = filter_visible_tables(session, actor=actor, filters=filters)
    except CatalogInvariantError as exc:
        raise HTTPException(422, str(exc)) from exc
    limit, offset = filters.get('limit', 100), filters.get('offset', 0)
    following = str(request.url.include_query_params(offset=offset + limit, limit=limit)) if offset + len(page.results) < page.count else None
    previous = str(request.url.include_query_params(offset=max(0, offset - limit), limit=limit)) if offset else None
    return {'count': page.count, 'next': following, 'previous': previous,
            'results': project_table_response(request, session, rows=page.results, actor=actor)}

@router.get('/meta-tables/{table_uid}/')
@router.get('/time-index-meta-tables/{table_uid}/')
def retrieve_table(table_uid: UUID, request: Request, actor: TrustedActorFacts = Depends(trusted_actor_facts),
                   session: Session = Depends(catalog_session)):
    row = authorized_table(session, actor, table_uid, reserved_policy='reconcile')
    if request.url.path.startswith('/time-index-meta-tables') and row.kind != 'time_index':
        raise HTTPException(404, 'TimeIndexMetaTable not found.')
    return project_table_response(request, session, rows=(row,), actor=actor)[0]
