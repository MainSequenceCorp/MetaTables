"""Visibility-safe body-filter action for the MetaTable client."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_response import project_table_response
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.table_body_filter import filter_visible_tables

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


@router.post("/filter/")
def filter_meta_tables(
    request: Request,
    filters: dict[str, Any],
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    if request.url.path.startswith("/time-index-meta-tables"):
        filters = {**filters, "time_indexed": True}
    requested_environment = filters.get("organization_environment_uid")
    if requested_environment is not None and str(requested_environment) != str(actor.environment_uid):
        raise HTTPException(status_code=404, detail="Environment not found.")
    try:
        page = filter_visible_tables(session, actor=actor, filters=filters)
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "count": page.count,
        "next": None,
        "previous": None,
        "results": project_table_response(request, session, rows=page.results, actor=actor),
    }
