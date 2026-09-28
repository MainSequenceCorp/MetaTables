"""Search visible table columns using the local catalog projection."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_response import project_table_response
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.table_body_filter import LIST_FIELDS, filter_visible_tables

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


def _query_filters(request: Request) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in request.query_params:
        if name in {"q", "code_repository_branch_uid", "current_code_repository_branch_uid", "list_tables"}:
            continue
        values = request.query_params.getlist(name)
        if name in LIST_FIELDS or name in {"labels__in", "namespaces", "namespace__in", "ordering"}:
            result[name] = [part for value in values for part in value.split(",") if part]
        elif name in {"limit", "offset"}:
            try:
                result[name] = int(values[-1])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"Invalid {name}.") from exc
        elif name in {"time_indexed", "namespace__isnull", "namespace__empty", "organization_environment__isnull"}:
            value = values[-1].lower()
            if value not in {"true", "false"}:
                raise HTTPException(status_code=422, detail=f"Invalid {name}.")
            result[name] = value == "true"
        else:
            result[name] = values[-1]
    return result


@router.get("/column-search/")
def column_search(
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    q = (request.query_params.get("q") or "").strip()
    if not q:
        raise HTTPException(status_code=422, detail="q is required.")
    filters = _query_filters(request)
    if request.url.path.startswith("/time-index-meta-tables"):
        filters = {**filters, "time_indexed": True}
    requested_environment = filters.get("organization_environment_uid")
    if requested_environment is not None and str(requested_environment) != str(actor.environment_uid):
        raise HTTPException(status_code=404, detail="Environment not found.")
    try:
        page = filter_visible_tables(session, actor=actor, filters=filters, column_q=q)
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "count": page.count,
        "next": None,
        "previous": None,
        "results": project_table_response(request, session, rows=page.results, actor=actor),
    }
