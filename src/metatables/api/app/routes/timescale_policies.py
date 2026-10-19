"""TimescaleDB compression/retention policies and job status (ADR 0015)."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends import timescale
from metatables.api.backend.backends.contracts import PhysicalConnectionUnavailable
from metatables.api.backend.domain.data_source_rules import (
    DataSourceAdmissionError,
    require_data_source_access,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import DataSource, MetaTable, TimeIndexTable
from metatables.api.backend.persistence.physical_operations import PhysicalOperationRepository
from metatables.api.backend.persistence.table_queries import TableQueryRepository

router = APIRouter(tags=["MetaTables"])


class TimescalePolicy(BaseModel):
    """`after: null` removes the policy; omitted options use Timescale's defaults."""

    model_config = ConfigDict(extra="forbid")

    after: str | None = Field(default=None, min_length=1, max_length=64)
    schedule_interval: str | None = Field(default=None, min_length=1, max_length=64)
    initial_start: datetime.datetime | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)


class TimescalePoliciesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    compression: TimescalePolicy
    retention: TimescalePolicy


class TimescalePolicyState(TimescalePolicy):
    job_id: int | None = None


class TimescaleJob(BaseModel):
    job_id: int
    kind: Literal["compression", "retention", "other"]
    proc_name: str | None = None
    table_uid: UUID | None = None
    table_identifier: str | None = None
    hypertable_schema: str | None = None
    hypertable_name: str | None = None
    scheduled: bool
    status: Literal["Scheduled", "Running", "Paused", "Failed"]
    schedule_interval: str | None = None
    last_run_status: str | None = None
    last_run_started_at: datetime.datetime | None = None
    last_successful_finish: datetime.datetime | None = None
    next_start: datetime.datetime | None = None
    total_runs: int | None = None
    total_failures: int | None = None
    last_error: str | None = None


class TimescaleEligibility(BaseModel):
    eligible: bool
    reason: str | None = None
    timescale_version: str | None = None


class TimescaleCompressionSettings(BaseModel):
    segmentby: list[str]
    orderby: str


class TimescaleCompressionStats(BaseModel):
    total_chunks: int | None = None
    compressed_chunks: int | None = None
    before_bytes: int | None = None
    after_bytes: int | None = None


class TimescaleTablePolicies(BaseModel):
    table_uid: UUID
    can_edit: bool
    eligibility: TimescaleEligibility
    compression: TimescalePolicyState
    retention: TimescalePolicyState
    compression_settings: TimescaleCompressionSettings
    compression_stats: TimescaleCompressionStats | None = None
    jobs: list[TimescaleJob]


class TimescaleJobsPage(BaseModel):
    data_source_uid: UUID
    timescale_version: str | None = None
    policy_count: int
    failed_count: int
    jobs: list[TimescaleJob]


def timescale_policy_reader() -> Callable[..., dict]:
    return timescale.read_table_policies


def timescale_policy_writer() -> Callable[..., None]:
    return timescale.apply_table_policies


def timescale_jobs_reader() -> Callable[..., dict]:
    return timescale.read_jobs


def _time_index_table(session: Session, table_uid: UUID, actor: TrustedActorFacts):
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
    specialization = session.get(TimeIndexTable, table_uid) if table is not None else None
    if specialization is None or table.provisioning_status != "active":
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    return table, specialization


def _timescale_source(sources: DataSourceProvider, table: MetaTable):
    source = sources.get(table.data_source_uid)
    if source.class_type != "timescale_db" or table.management_mode == "external_registered":
        raise HTTPException(status_code=404, detail="timescale_policies_unavailable")
    return source


def _physical(table, specialization, source) -> dict:
    return {
        "schema": table.physical_schema or source.connection.default_schema,
        "table": table.physical_table_name,
        "time_index_name": specialization.time_index_name,
        "identity_dimensions": tuple(specialization.index_names[1:]),
    }


def _unavailable(exc: Exception) -> HTTPException:
    if isinstance(exc, (DataSourceAdmissionError, timescale.TimescaleError)):
        return HTTPException(status_code=exc.status_code, detail=exc.code)
    return HTTPException(status_code=503, detail="DataSource is unavailable.")


def _response(table, source, state: dict, *, writer: bool) -> TimescaleTablePolicies:
    jobs = [
        {**job, "table_uid": table.uid, "table_identifier": table.identifier}
        for job in state["jobs"]
    ]
    return TimescaleTablePolicies(
        **{**state, "jobs": jobs},
        table_uid=table.uid,
        can_edit=writer and source.storage_access_mode == "read_write",
    )


_FAILURES = (
    DataSourceAdmissionError,
    DataSourceIntegrationError,
    PhysicalConnectionUnavailable,
    timescale.TimescaleError,
)


@router.get("/meta-tables/{table_uid}/timescale-policies/")
@router.get("/meta-tables/{table_uid}/timescale-policies", include_in_schema=False)
def get_timescale_policies(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    read: Callable[..., dict] = Depends(timescale_policy_reader),
) -> TimescaleTablePolicies:
    """Read a time-index table's policies, job status and compression stats from TimescaleDB."""
    table, specialization = _time_index_table(session, table_uid, actor)
    try:
        source = _timescale_source(sources, table)
        state = read(source=source, **_physical(table, specialization, source))
    except _FAILURES as exc:
        raise _unavailable(exc) from exc
    writer = GrantRepository(session).may_access_table(table_uid=table.uid, actor=actor, action="tables.update")
    return _response(table, source, state, writer=writer)


@router.put("/meta-tables/{table_uid}/timescale-policies/")
@router.put("/meta-tables/{table_uid}/timescale-policies", include_in_schema=False)
def put_timescale_policies(
    table_uid: UUID,
    payload: TimescalePoliciesUpdate,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    apply: Callable[..., None] = Depends(timescale_policy_writer),
    read: Callable[..., dict] = Depends(timescale_policy_reader),
) -> TimescaleTablePolicies:
    """Replace both policies. Writers only; the change is journaled with the caller."""
    table, specialization = _time_index_table(session, table_uid, actor)
    if not GrantRepository(session).may_access_table(table_uid=table.uid, actor=actor, action="tables.update"):
        raise HTTPException(status_code=403, detail="write_access_required")
    try:
        source = _timescale_source(sources, table)
        require_data_source_access(source, access="write")
    except _FAILURES as exc:
        raise _unavailable(exc) from exc
    physical = _physical(table, specialization, source)
    repo = PhysicalOperationRepository(session)
    operation, _ = repo.plan(
        table_uid=table.uid,
        operation_kind="timescale_policy",
        idempotency_key=f"timescale_policy:{uuid4()}",
        requested_by_user_uid=actor.user_uid,
    )
    repo.start(operation_uid=operation.uid)
    session.commit()
    try:
        apply(
            source=source,
            **physical,
            compression=timescale.Policy(**payload.compression.model_dump()),
            retention=timescale.Policy(**payload.retention.model_dump()),
        )
    except _FAILURES as exc:
        session.rollback()
        repo.record_failed(
            operation_uid=operation.uid,
            safe_error_code=getattr(exc, "code", "data_source_unavailable"),
        )
        session.commit()
        raise _unavailable(exc) from exc
    repo.record_applied(operation_uid=operation.uid)
    session.commit()
    try:
        state = read(source=source, **physical)
    except _FAILURES as exc:
        raise _unavailable(exc) from exc
    return _response(table, source, state, writer=True)


@router.get("/data-sources/{source_uid}/timescale-jobs/", tags=["DataSources"])
@router.get("/data-sources/{source_uid}/timescale-jobs", include_in_schema=False)
def get_timescale_jobs(
    source_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    read: Callable[..., dict] = Depends(timescale_jobs_reader),
) -> TimescaleJobsPage:
    """List TimescaleDB jobs: admins see all, other Users only jobs of tables they can read."""
    row = session.get(DataSource, source_uid)
    if row is None or row.class_type != "timescale_db":
        raise HTTPException(status_code=404, detail="DataSource not found.")
    try:
        source = sources.get(source_uid)
        state = read(source=source)
    except _FAILURES as exc:
        raise _unavailable(exc) from exc
    default_schema = source.connection.default_schema
    tables = {
        (schema or default_schema, name): (uid, identifier)
        for uid, identifier, schema, name in session.execute(
            select(
                MetaTable.uid, MetaTable.identifier,
                MetaTable.physical_schema, MetaTable.physical_table_name,
            ).where(
                MetaTable.data_source_uid == source_uid,
                GrantRepository.table_access_predicate(actor),
            )
        )
    }
    jobs = []
    for job in state["jobs"]:
        match = tables.get((job["hypertable_schema"], job["hypertable_name"]))
        if match is None and not actor.is_admin:
            continue
        if match is not None:
            job = {**job, "table_uid": match[0], "table_identifier": match[1]}
        jobs.append(job)
    return TimescaleJobsPage(
        data_source_uid=source_uid,
        timescale_version=state["timescale_version"],
        policy_count=sum(job["kind"] != "other" for job in jobs),
        failed_count=sum(job["status"] == "Failed" for job in jobs),
        jobs=jobs,
    )
