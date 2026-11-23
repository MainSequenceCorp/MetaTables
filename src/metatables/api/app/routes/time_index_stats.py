"""Permission-filtered time-index catalog statistics."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.models import TimeIndexTable
from metatables.api.backend.persistence.table_queries import TableQueryRepository

router = APIRouter(tags=["TimeIndexMetaTables"])


class TimeIndexStatsResponse(BaseModel):
    multi_index_stats: dict[str, Any] | None
    multi_index_column_stats: dict[str, Any] | None


@router.get("/meta-tables/{table_uid}/stats", tags=["MetaTables"])
@router.get("/meta-tables/{table_uid}/stats/", include_in_schema=False)
@router.get("/time-index-meta-tables/{table_uid}/get-stats/")
def get_time_index_stats(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> TimeIndexStatsResponse:
    """Read stored statistics for a visible time-index table without recomputing them."""
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor, action="tables.get_data")
    specialization = session.get(TimeIndexTable, table_uid) if table is not None else None
    if specialization is None:
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    return TimeIndexStatsResponse(**stats_payload(specialization.index_stats))


def stats_payload(index_stats: Any) -> dict[str, Any]:
    """Stored statistics as ``get-stats`` and a chunk insert answer them."""
    stored = index_stats if isinstance(index_stats, dict) else {}
    multi_index = stored.get("multi_index_stats")
    if "multi_index_stats" not in stored:
        # Physical writers store progress directly; enveloped values are also
        # supported. Preserve every statistics key rather than a fixed subset.
        multi_index = {
            name: value for name, value in stored.items()
            if name != "multi_index_column_stats"
        } or None
    return {
        "multi_index_stats": multi_index,
        "multi_index_column_stats": stored.get("multi_index_column_stats"),
    }
