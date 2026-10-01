"""Permission-filtered, read-only pipeline for a table's Updates view."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.update_pipeline import table_update_pipeline

router = APIRouter(prefix="/meta-tables", tags=["MetaTables"])


@router.get("/{table_uid}/update-graph/")
def get_table_update_graph(
    table_uid: UUID,
    direction: Literal["upstream", "downstream", "both"] = "both",
    update_uid: UUID | None = None,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    try:
        return table_update_pipeline(session, table_uid=table_uid, actor=actor,
                                     direction=direction, update_uid=update_uid)
    except CatalogInvariantError as exc:
        status = 409 if "limit" in str(exc) else 404
        raise HTTPException(status, detail=str(exc)) from exc
