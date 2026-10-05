"""Rank visible tables by meaning and columns (ADR 0018)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.column_search import _query_filters
from metatables.api.app.routes.table_response import project_table_response
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.models import MetaTable
from metatables.api.backend.search.ranking import search_tables

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])

MAX_LIMIT = 100


@router.get("/search/")
def search(
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Merge keyword and meaning rankings over the caller's visible tables."""
    q = (request.query_params.get("q") or "").strip()
    if not q:
        raise HTTPException(status_code=422, detail="q is required.")
    filters = _query_filters(request)
    limit = filters.pop("limit", 20)
    for control in ("offset", "ordering"):
        filters.pop(control, None)
    if not 1 <= limit <= MAX_LIMIT:
        raise HTTPException(status_code=422, detail=f"limit must be between 1 and {MAX_LIMIT}.")
    if request.url.path.startswith("/time-index-meta-tables"):
        filters["time_indexed"] = True
    try:
        outcome = search_tables(session, actor=actor, q=q, filters=filters, limit=limit)
    except CatalogInvariantError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    uids = [hit.table_uid for hit in outcome.hits]
    rows = {row.uid: row for row in session.scalars(select(MetaTable).where(MetaTable.uid.in_(uids)))}
    hits = [hit for hit in outcome.hits if hit.table_uid in rows]
    tables = project_table_response(request, session, rows=[rows[hit.table_uid] for hit in hits], actor=actor)
    return {
        "q": q,
        "semantic": outcome.semantic,
        "count": len(hits),
        "results": [
            {"table": table, "score": round(hit.score, 6), "matched_columns": hit.matched_columns}
            for hit, table in zip(hits, tables)
        ],
    }
