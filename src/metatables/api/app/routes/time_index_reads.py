"""Public-client time-index reads with local grants and current DataSource material."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    TimeIndexQueryError,
    fetch_time_index_query,
)
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    TimeIndexTable,
    UpdateNode,
)
from metatables.api.backend.persistence.table_queries import TableQueryRepository
from metatables.api.backend.persistence.table_response import project_meta_tables

router = APIRouter(prefix="/time-index-meta-tables", tags=["TimeIndexMetaTables"])


class DimensionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_filters: dict[str, list[Any]] | None = None
    index_coordinates: list[dict[str, Any]] | None = Field(default=None, max_length=100)
    dimension_range_map: list[dict[str, Any]] | None = Field(default=None, max_length=100)


class RangeRead(DimensionSelection):
    start_date: Any = None
    end_date: Any = None
    great_or_equal: bool | None = True
    less_or_equal: bool | None = True
    columns: list[str] | None = Field(default=None, max_length=128)
    offset: int = Field(default=0, ge=0, le=1_000_000)
    limit: int = Field(default=500, ge=1, le=10_000)
    table_update_uid: UUID | None = None


def physical_time_index_reader() -> Callable[..., dict | list]:
    return fetch_time_index_query


def _visible_table(
    session: Session, *, table_uid: UUID, actor: TrustedActorFacts
) -> tuple[MetaTable, TimeIndexTable, tuple[str, ...]]:
    table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor, action="tables.get_data")
    specialization = session.get(TimeIndexTable, table_uid) if table is not None else None
    if table is None or specialization is None or table.provisioning_status != "active":
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    projected_columns = tuple(
        session.scalars(
            select(MetaTableColumn.name).where(MetaTableColumn.meta_table_uid == table_uid)
        )
    )
    known = tuple(dict.fromkeys((*specialization.index_names, *projected_columns)))
    return table, specialization, known


def _read(
    *,
    session: Session,
    actor: TrustedActorFacts,
    sources: DataSourceProvider,
    physical_read: Callable[..., dict | list],
    table_uid: UUID,
    payload: DimensionSelection,
    latest: bool,
) -> dict | list:
    table, specialization, columns = _visible_table(
        session, table_uid=table_uid, actor=actor
    )
    try:
        source = sources.get(
            table.data_source_uid,
        )
        from metatables.api.backend.backends.operations import caller_table_source
        source = caller_table_source(source, session, actor, table_uid=table_uid)
        params: dict[str, Any] = {
            "source": source,
            "physical_schema": table.physical_schema,
            "physical_table_name": table.physical_table_name,
            "time_index_name": specialization.time_index_name,
            "identity_dimensions": tuple(specialization.index_names[1:]),
            "allowed_columns": columns,
            "dimension_filters": payload.dimension_filters,
            "index_coordinates": payload.index_coordinates,
            "dimension_range_map": payload.dimension_range_map,
            "latest": latest,
        }
        if isinstance(payload, RangeRead):
            params.update(
                start_date=payload.start_date,
                end_date=payload.end_date,
                great_or_equal=payload.great_or_equal is True,
                less_or_equal=payload.less_or_equal is True,
                columns=payload.columns,
                limit=payload.limit,
                offset=payload.offset,
            )
        from metatables.api.backend.contracts.values import coerce_selection
        column_types = dict(session.execute(select(MetaTableColumn.name, MetaTableColumn.data_type).where(MetaTableColumn.meta_table_uid == table.uid)).all())
        params["column_types"] = column_types
        return physical_read(**coerce_selection(params, column_types))
    except DataSourceAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    except TimeIndexQueryError as exc:
        status = 409 if exc.code == "physical_time_index_query_failed" else 422
        raise HTTPException(status_code=status, detail=exc.code) from exc


@router.post("/{table_uid}/get-last-observation/")
def get_last_observation(
    table_uid: UUID,
    payload: DimensionSelection,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_read: Callable[..., dict | list] = Depends(physical_time_index_reader),
) -> list[dict]:
    result = _read(
        session=session, actor=actor, sources=sources, physical_read=physical_read,
        table_uid=table_uid, payload=payload, latest=True,
    )
    return result


@router.post("/{table_uid}/get-data-between-dates-from-remote/")
def get_data_between_dates_from_remote(
    table_uid: UUID,
    payload: RangeRead,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_read: Callable[..., dict | list] = Depends(physical_time_index_reader),
) -> dict:
    if payload.table_update_uid is not None:
        raise HTTPException(status_code=422, detail="table_update_uid belongs to the update route.")
    result = _read(
        session=session, actor=actor, sources=sources, physical_read=physical_read,
        table_uid=table_uid, payload=payload, latest=False,
    )
    return result


@router.post("/get-data-between-dates-from-table-update/")
def get_data_between_dates_from_table_update(
    payload: RangeRead,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_read: Callable[..., dict | list] = Depends(physical_time_index_reader),
) -> dict:
    if payload.table_update_uid is None:
        raise HTTPException(status_code=422, detail="table_update_uid is required.")
    update = session.get(UpdateNode, payload.table_update_uid)
    if (
        update is None
    ):
        raise HTTPException(status_code=404, detail="TimeIndexTableUpdate not found.")
    table, _specialization, _columns = _visible_table(
        session, table_uid=update.output_table_uid, actor=actor
    )
    result = _read(
        session=session, actor=actor, sources=sources, physical_read=physical_read,
        table_uid=table.uid, payload=payload, latest=False,
    )
    result["output_table"] = project_meta_tables(session, rows=(table,), actor=actor)[0]
    return result
