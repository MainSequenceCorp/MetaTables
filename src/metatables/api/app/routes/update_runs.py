"""Historical update-run API for the public client."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence import run_graphs
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import (
    MetaTable,
    TimeIndexTable,
    UpdateDependency,
    UpdateDetails,
    UpdateNode,
    UpdateRun,
    UpdateTableDependency,
    utc_now,
)
from metatables.api.backend.persistence.updates import UpdateExecutionActive, UpdateRepository

router = APIRouter(prefix="/table-update-runs", tags=["TimeIndexTableUpdates"])
execution_router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


class CreateUpdateRun(BaseModel):
    time_index_table_update_uid: UUID
    update_time_start: datetime = Field(default_factory=utc_now)
    update_time_end: datetime | None = None
    error_on_update: bool = False
    trace_id: str | None = Field(default=None, max_length=255)


class PlanNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    update_uid: UUID
    update_hash: str = Field(max_length=255)
    upstream_update_uids: list[UUID] = Field(default_factory=list, max_length=500)
    input_table_uids: list[UUID] = Field(default_factory=list, max_length=500)


class GraphPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    update_tree: bool = True
    update_only_tree: bool = False
    nodes: list[PlanNode] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def execution_options(self):
        if self.update_only_tree and not self.update_tree:
            raise ValueError("Dependency-only execution requires update_tree")
        return self


class StartExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_run_uid: UUID | None = None
    trace_id: str | None = Field(default=None, max_length=255)
    admission_uid: UUID | None = None
    root_run_uid: UUID | None = None
    graph_plan: GraphPlan | None = None
    # A root with nothing to run first records its calculation as running here,
    # instead of in a separate node-state request (MetaTables #154).
    start_calculation: bool = False

    @model_validator(mode="after")
    def graph_admission(self):
        if self.graph_plan is not None and self.root_run_uid is not None:
            raise ValueError("A dependency admission cannot create a root graph")
        if self.start_calculation and self.graph_plan is None:
            raise ValueError("Only a root admission can start its calculation")
        if (self.graph_plan is not None or self.root_run_uid is not None) and self.admission_uid is None:
            raise ValueError("Graph admission requires admission_uid")
        return self


class FinishExecutionRequest(BaseModel):
    log_capture_status: Literal["available", "unavailable"] | None = None
    table_update_run_uid: UUID
    error_on_update: bool


def _run_payload(run: UpdateRun) -> dict:
    return {
        "uid": str(run.uid),
        "log_capture": run.log_capture,
        "table_update_uid": str(run.update_uid),
        "update_time_start": run.started_at,
        "update_time_end": run.ended_at,
        "error_on_update": run.error_on_update,
        "trace_id": run.trace_id,
        **run_graphs.run_summary(run),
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
    lock_catalog(session)
    update = session.get(UpdateNode, payload.time_index_table_update_uid)
    if (
        update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters")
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
    request: Request,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
) -> dict:
    lock_catalog(session)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters")
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    inputs = set(session.scalars(select(UpdateTableDependency.upstream_table_uid).where(UpdateTableDependency.update_uid == update_uid)))
    upstream = list(session.scalars(select(UpdateNode).join(UpdateDependency, UpdateDependency.upstream_update_uid == UpdateNode.uid).where(UpdateDependency.update_uid == update_uid)))
    inputs.update(node.output_table_uid for node in upstream)
    if payload.root_run_uid is None and any(not GrantRepository(session).may_access_table(table_uid=uid, actor=actor, action="tables.get_data") for uid in inputs):
        raise HTTPException(404, "An update input is unavailable.")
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
        signature = run_graphs.fingerprint(update_uid, actor, payload.model_dump(mode="json"))
        run = session.scalar(select(UpdateRun).where(UpdateRun.admission_uid == payload.admission_uid)) if payload.admission_uid else None
        if run is not None:
            if run.admission_fingerprint != signature:
                raise CatalogInvariantError("Admission identity was already used for a different request")
        else:
            snapshot = run_graphs.build_snapshot(session, actor, update_uid, payload.graph_plan.model_dump(mode="json")) if payload.graph_plan else None
            graph = run_graphs.admit_dependency(session, actor, payload.root_run_uid, update_uid, payload.trace_id) if payload.root_run_uid else None
            run = UpdateRepository(session).start_execution(
                update_uid=update_uid, trace_id=payload.trace_id, actor_user_uid=actor.user_uid,
            )
            run.admission_uid = payload.admission_uid
            run.admission_fingerprint = signature if payload.admission_uid else None
            from metatables.api.backend.integrations.run_logs import capture_for_run
            run.log_capture = capture_for_run(request.app.state.runtime, payload.job_run_uid)
            if snapshot is not None:
                run_graphs.create_graph(session, run, snapshot)
                if payload.start_calculation:
                    session.flush()
                    run_graphs.node_progress(session, run, "running")
            elif graph is not None:
                run_graphs.link_dependency(graph, run)
        session.commit()
    except UpdateExecutionActive as exc:
        # The dependent run waits for the holding run instead of failing (MetaTables #148).
        session.rollback()
        raise HTTPException(status_code=409, detail={
            "code": exc.code, "message": str(exc),
            "execution_run_uid": str(exc.run_uid) if exc.run_uid else None}) from exc
    except run_graphs.RunPlanDiffers as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc)}) from exc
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
    lock_catalog(session)
    update = session.get(UpdateNode, update_uid)
    if (
        update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters")
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    try:
        run = UpdateRepository(session).finish_execution(
            update_uid=update_uid,
            run_uid=payload.table_update_run_uid,
            error_on_update=payload.error_on_update,
        )
        if payload.log_capture_status is not None and run.log_capture:
            run.log_capture = {**run.log_capture, "status": payload.log_capture_status}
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


class NodeProgressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["running", "skipped"]
    reason: Literal["up_to_date", "dependencies_only"] | None = None

    @model_validator(mode="after")
    def valid_reason(self):
        if (self.state == "skipped") != (self.reason is not None):
            raise ValueError("Skipped nodes require a reason; running nodes have none")
        return self


@router.patch("/{run_uid}/node-state/")
def report_node_progress(run_uid: UUID, payload: NodeProgressRequest,
                         actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    lock_catalog(session)
    run = session.get(UpdateRun, run_uid)
    update = session.get(UpdateNode, run.update_uid) if run else None
    if update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters"):
        raise HTTPException(404, "Run not found.")
    try:
        run_graphs.node_progress(session, run, payload.state, payload.reason)
        session.commit()
    except CatalogInvariantError as exc:
        session.rollback()
        raise HTTPException(409, str(exc)) from exc
    return _run_payload(run)


@router.get("/{run_uid}/graph/")
def get_run_graph(run_uid: UUID, actor=Depends(trusted_actor_facts), session: Session = Depends(catalog_session)):
    run = session.get(UpdateRun, run_uid)
    update = session.get(UpdateNode, run.update_uid) if run else None
    if update is None or not GrantRepository(session).may_access_table(table_uid=update.output_table_uid, actor=actor):
        raise HTTPException(404, "Run not found.")
    result = run_graphs.read_graph(session, actor, run)
    if result is None:
        raise HTTPException(404, "Run not found.")
    return result
