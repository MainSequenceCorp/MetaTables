"""Delete a time-index suffix under the current local table edit grant."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.app.auth.boundary import trusted_actor_facts
from api.app.auth.local_actor import catalog_session
from api.app.routes.table_introspection import data_source_provider
from api.backend.contracts.values import coerce_selection
from api.backend.domain.data_source_rules import DataSourceAdmissionError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_connection import PhysicalConnectionUnavailable
from api.backend.integrations.postgresql_time_index_delete import (
    TimeIndexDeleteError,
    TimeIndexDeleteOutcomeUnknown,
    TimeIndexDeleteSnapshot,
    delete_postgresql_time_index_tail,
)
from api.backend.integrations.postgresql_time_index_queries import TimeIndexQueryError
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable, MetaTableColumn, TimeIndexTable

router = APIRouter(prefix="/time-index-meta-tables", tags=["TimeIndexMetaTables"])


class DeleteAfterDateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    after_date: Any = None
    dimension_filters: dict[str, list[Any]] | None = None
    index_coordinates: list[dict[str, Any]] | None = Field(default=None, max_length=100)
    dimension_range_map: list[dict[str, Any]] | None = Field(default=None, max_length=100)


def physical_time_index_deleter() -> Callable[..., TimeIndexDeleteSnapshot]:
    return delete_postgresql_time_index_tail


@router.post("/{table_uid}/delete-after-date/")
def delete_after_date(
    table_uid: UUID,
    payload: DeleteAfterDateRequest,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_delete: Callable[..., TimeIndexDeleteSnapshot] = Depends(physical_time_index_deleter),
) -> dict:
    """Hold the catalog Environment lock until physical and stats commits finish."""
    scoped = bool(payload.index_coordinates or payload.dimension_range_map)
    scoped = (
        scoped or any(payload.dimension_filters.values()) if payload.dimension_filters else scoped
    )
    if payload.after_date is None and not scoped:
        raise HTTPException(status_code=422, detail="after_date or a dimension scope is required.")
    lock_environment(session, actor.environment_uid)
    table = session.get(MetaTable, table_uid, with_for_update=True)
    specialization = session.get(TimeIndexTable, table_uid, with_for_update=True)
    if (
        table is None
        or specialization is None
        or table.organization_uid != actor.organization_uid
        or table.environment_uid != actor.environment_uid
        or table.provisioning_status != "active"
        or not GrantRepository(session).may_access_table(
            table_uid=table_uid, actor=actor, edit=True
        )
    ):
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    try:
        source = sources.get(
            table.data_source_uid,
            organization_uid=actor.organization_uid,
            environment_uid=actor.environment_uid,
        )
        selection = coerce_selection(
            {
                "dimension_filters": payload.dimension_filters,
                "index_coordinates": payload.index_coordinates,
                "dimension_range_map": payload.dimension_range_map,
            },
            dict(
                session.execute(
                    select(MetaTableColumn.name, MetaTableColumn.data_type).where(
                        MetaTableColumn.meta_table_uid == table.uid
                    )
                ).all()
            ),
        )
        snapshot = physical_delete(
            source=source,
            physical_schema=table.physical_schema,
            physical_table_name=table.physical_table_name,
            time_index_name=specialization.time_index_name,
            identity_dimensions=tuple(specialization.index_names[1:]),
            after_date=payload.after_date,
            **selection,
        )
    except DataSourceAdmissionError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    except TimeIndexDeleteOutcomeUnknown as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail=exc.code) from exc
    except (TimeIndexDeleteError, TimeIndexQueryError) as exc:
        session.rollback()
        status = 409 if exc.code == "physical_time_index_delete_failed" else 422
        raise HTTPException(status_code=status, detail=exc.code) from exc
    specialization.index_stats = snapshot.multi_index_stats or {}
    try:
        session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise HTTPException(
            status_code=503,
            detail="Catalog reconciliation is required after physical deletion.",
        ) from exc
    return {
        "ok": True,
        "time_index_meta_table_uid": str(table_uid),
        "deleted_count": snapshot.deleted_count,
        "table_empty": snapshot.table_empty,
        "dimension_filters": payload.dimension_filters or {},
        "index_coordinates": payload.index_coordinates or [],
        "stats": {
            "multi_index_stats": snapshot.multi_index_stats,
            "multi_index_column_stats": None,
        },
    }
