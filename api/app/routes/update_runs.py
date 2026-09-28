"""Historical update-run API for the mirrored public client."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import (
    MetaTable,
    TimeIndexTable,
    UpdateDependency,
    UpdateDetails,
    UpdateNode,
    UpdateRun,
    utc_now,
)
from api.backend.persistence.updates import UpdateRepository

router = APIRouter(prefix="/table-update-runs", tags=["TimeIndexTableUpdates"])
execution_router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class CreateUpdateRun(BaseModel):
    time_index_table_update_uid: UUID
    update_time_start: datetime = Field(default_factory=utc_now)
    update_time_end: datetime | None = None
    error_on_update: bool = False
    trace_id: str | None = Field(default=None, max_length=255)


class StartExecutionRequest(BaseModel):
    trace_id: str | None = Field(default=None, max_length=255)


class FinishExecutionRequest(BaseModel):
    table_update_run_uid: UUID
    error_on_update: bool


def _run_payload(run: UpdateRun) -> dict:
    return {
        "uid": str(run.uid),
        "table_update_uid": str(run.update_uid),
        "update_time_start": run.started_at,
        "update_time_end": run.ended_at,
        "error_on_update": run.error_on_update,
        "trace_id": run.trace_id,
        "updated_by_user_uid": (
            str(run.updated_by_user_uid) if run.updated_by_user_uid else None
        ),
    }


@router.post("/", status_code=201)
def create_update_run(
    payload: CreateUpdateRun,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_environment(session, actor.environment_uid)
    update = session.get(UpdateNode, payload.time_index_table_update_uid)
    if (
        update is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    try:
        run = UpdateRepository(session).create_run_record(
            update_uid=update.uid,
            started_at=payload.update_time_start,
            ended_at=payload.update_time_end,
            error_on_update=payload.error_on_update,
            trace_id=payload.trace_id,
            actor_user_uid=actor.user_uid,
        )
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _run_payload(run)


@execution_router.patch("/{update_uid}/set-start-of-execution/", status_code=201)
def start_execution(
    update_uid: UUID,
    payload: StartExecutionRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_environment(session, actor.environment_uid)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    table = session.get(TimeIndexTable, update.output_table_uid)
    if table is None:
        raise HTTPException(status_code=409, detail="Output time-index table is missing.")
    stats = table.index_stats if isinstance(table.index_stats, dict) else {}
    upstream_uids = [
        str(uid)
        for uid in session.scalars(
            select(UpdateDependency.upstream_update_uid)
            .where(UpdateDependency.update_uid == update_uid)
            .order_by(UpdateDependency.upstream_update_uid)
        )
    ]
    try:
        run = UpdateRepository(session).start_execution(
            update_uid=update_uid,
            trace_id=payload.trace_id,
            actor_user_uid=actor.user_uid,
        )
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "table_update_run": _run_payload(run),
        "global_index_progress": stats.get("_GLOBAL_") or stats.get("global_index_progress"),
        "index_progress": stats.get("index_progress"),
        "index_min": stats.get("index_min"),
        "multi_index_column_stats": stats.get("multi_index_column_stats"),
        "time_index_name": table.time_index_name,
        "index_names": table.index_names,
        "upstream_update_uids": upstream_uids,
    }


@execution_router.patch("/{update_uid}/set-end-of-execution/")
def finish_execution(
    update_uid: UUID,
    payload: FinishExecutionRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    """Close the exact run of an editable update and return its current state."""
    lock_environment(session, actor.environment_uid)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None
        or update.organization_uid != actor.organization_uid
        or update.environment_uid != actor.environment_uid
        or not GrantRepository(session).may_access_table(
            table_uid=update.output_table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    try:
        run = UpdateRepository(session).finish_execution(
            update_uid=update_uid,
            run_uid=payload.table_update_run_uid,
            error_on_update=payload.error_on_update,
        )
        details = session.get(UpdateDetails, update_uid)
        table = session.get(MetaTable, update.output_table_uid)
        if details is None or table is None:
            raise CatalogInvariantError("Update catalog is incomplete")
        response = {
            "metadata": {
                "uid": str(update.uid),
                "update_hash": update.update_hash,
                "build_configuration": update.build_configuration,
                "table_updater_source_code_git_hash": update.table_updater_source_code_git_hash,
                "table_updater_source_code": None,
                "ogm_dependencies_linked": update.ogm_dependencies_linked,
                "update_details": {
                    "table_update_uid": str(update.uid),
                    "active_update": details.active_update,
                    "update_pid": details.update_pid,
                    "error_on_last_update": details.error_on_last_update,
                    "last_update": details.last_update,
                    "active_update_status": details.active_update_status,
                    "update_priority": details.update_priority,
                    "update_statistics": details.update_statistics,
                },
                "output_table": {
                    "uid": str(table.uid),
                    "data_source_uid": str(table.data_source_uid),
                    "identifier": table.identifier,
                    "management_mode": table.management_mode,
                    "provisioning_status": table.provisioning_status,
                    "schema_management_mode": table.schema_management_mode,
                    "physical_schema": table.physical_schema,
                    "physical_table_name": table.physical_table_name,
                },
                "labels": [],
            },
            "table_update_run": _run_payload(run),
        }
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return response
