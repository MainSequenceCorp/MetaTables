"""Permission-filtered MetaTable foreign-key graph API."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.schema_graph import SchemaGraphRepository

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


@router.get("/{table_uid}/schema-graph")
def get_schema_graph(
    table_uid: UUID,
    depth: int = Query(default=1),
    include_incoming: bool = Query(default=False),
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    try:
        return SchemaGraphRepository(session).get(
            root_uid=table_uid,
            actor=actor,
            depth=max(1, min(depth, 5)),
            include_incoming=include_incoming,
        )
    except CatalogInvariantError as exc:
        if "does not exist" in str(exc):
            raise HTTPException(status_code=404, detail="MetaTable not found.") from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
