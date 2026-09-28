"""Permission-filtered time-index catalog statistics."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.models import TimeIndexTable
from api.backend.persistence.table_queries import TableQueryRepository

router = APIRouter(prefix="/time-index-meta-tables", tags=["TimeIndexMetaTables"])


@router.get("/{table_uid}/get-stats/")
def get_time_index_stats(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    specialization = session.get(TimeIndexTable, table_uid) if table is not None else None
    if specialization is None:
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    stored = specialization.index_stats if isinstance(specialization.index_stats, dict) else {}
    multi_index = stored.get("multi_index_stats")
    if not isinstance(multi_index, dict):
        multi_index = {
            name: stored[name]
            for name in ("_GLOBAL_", "index_progress", "index_min")
            if name in stored
        }
    return {
        "multi_index_stats": multi_index,
        "multi_index_column_stats": stored.get("multi_index_column_stats"),
    }
