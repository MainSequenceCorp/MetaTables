"""Table-governed run logs with one contract for both runtime adapters."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.update_crud import admitted_update
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.run_logs import _query, read_logs
from api.backend.persistence.models import UpdateRun
from metatables.log_contract import LogPage

router = APIRouter(tags=["TimeIndexTableUpdates"])


class LogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=50, ge=1, le=500)
    level: Literal["debug", "info", "warning", "error", "critical"] | None = None
    event: str | None = Field(default=None, max_length=512)
    start_time: datetime | None = None
    end_time: datetime | None = None
    run_uid: UUID | None = None


@router.get("/table-update-runs/{run_uid}/logs/", response_model=LogPage)
def run_logs(
    run_uid: UUID,
    request: Request,
    query: Annotated[LogQuery, Query()],
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
):
    run = session.get(UpdateRun, run_uid)
    if run is None:
        raise HTTPException(404, "Run not found.")
    if request.query_params.get("run_uid") not in (None, str(run_uid)):
        raise HTTPException(422, "Run filter differs from the selected run.")
    admitted_update(session, actor, run.update_uid)
    state = request.app.state.runtime
    return read_logs(state, state.log_snapshots, [run], request.query_params, scope=str(run_uid))


@router.get("/time-index-table-updates/{update_uid}/logs/", response_model=LogPage)
def update_logs(
    update_uid: UUID,
    request: Request,
    query: Annotated[LogQuery, Query()],
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
):
    admitted_update(session, actor, update_uid)
    query = _query(request.query_params)
    end = query["end_time"] or datetime.now(timezone.utc)
    start = query["start_time"] or end - timedelta(days=7)
    statement = select(UpdateRun).where(
        UpdateRun.update_uid == update_uid,
        UpdateRun.started_at <= end,
        or_(UpdateRun.ended_at.is_(None), UpdateRun.ended_at >= start),
    )
    if request.query_params.get("run_uid"):
        try:
            statement = statement.where(UpdateRun.uid == UUID(request.query_params["run_uid"]))
        except ValueError:
            raise HTTPException(422, "Invalid run UID.") from None
    runs = list(
        session.scalars(statement.order_by(UpdateRun.started_at.desc(), UpdateRun.uid).limit(21))
    )
    state = request.app.state.runtime
    return read_logs(state, state.log_snapshots, runs, request.query_params, scope=str(update_uid))
