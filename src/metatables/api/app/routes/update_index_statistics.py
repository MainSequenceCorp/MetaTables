"""Refresh one output table's last observed time from its physical DataSource."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.table_introspection import data_source_provider
from metatables.api.backend.backends.operations import (
    PhysicalConnectionUnavailable,
    PhysicalIndexStatistics,
    PhysicalIndexStatisticsError,
    fetch_index_statistics,
)
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.domain.index_statistics import (
    IndexStatisticsError,
    merge_index_statistics,
)
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable, TimeIndexTable
from metatables.api.backend.persistence.table_queries import TableQueryRepository

router = APIRouter(prefix="/time-index-table-updates", tags=["TimeIndexTableUpdates"])


def physical_index_statistics_reader() -> Callable[..., PhysicalIndexStatistics]:
    return fetch_index_statistics


@router.get("/{table_uid}/set-last-update-index-time/")
def set_last_update_index_time(
    table_uid: UUID,
    actor: TrustedActorFacts = Depends(trusted_actor_facts),
    session: Session = Depends(catalog_session),
    sources: DataSourceProvider = Depends(data_source_provider),
    physical_read: Callable[..., PhysicalIndexStatistics] = Depends(
        physical_index_statistics_reader
    ),
) -> dict:
    """Keep the inherited client path; its UID refers to the output table."""
    table = TableQueryRepository(session).get_visible(
        table_uid=table_uid, actor=actor, action="tables.operate_updaters"
    )
    specialization = session.get(TimeIndexTable, table_uid) if table is not None else None
    if table is None or specialization is None or table.provisioning_status != "active":
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    source_uid = table.data_source_uid
    physical_schema = table.physical_schema
    physical_table_name = table.physical_table_name
    time_index_name = specialization.time_index_name
    identity_dimensions = tuple(specialization.index_names[1:])
    column_types = TableQueryRepository(session).column_types(
        table_uid=table_uid, names=identity_dimensions
    )
    try:
        source = sources.get(
            source_uid,
        )
        from metatables.api.backend.backends.operations import caller_table_source
        source = caller_table_source(source, session, actor, table_uid=table_uid, finalize=True)
        if (table.data_source_uid != source_uid or table.physical_schema != physical_schema
                or table.physical_table_name != physical_table_name
                or specialization.time_index_name != time_index_name
                or tuple(specialization.index_names[1:]) != identity_dimensions):
            raise HTTPException(409, "Table changed during admission.")
        physical = physical_read(
            source=source,
            physical_schema=physical_schema,
            physical_table_name=physical_table_name,
            time_index_name=time_index_name,
            identity_dimensions=identity_dimensions,
            column_types=column_types,
        )
    except DataSourceAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    except (DataSourceIntegrationError, PhysicalConnectionUnavailable) as exc:
        raise HTTPException(status_code=503, detail="DataSource is unavailable.") from exc
    except PhysicalIndexStatisticsError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc

    current = session.get(MetaTable, table_uid, with_for_update=True)
    specialization = session.get(TimeIndexTable, table_uid, with_for_update=True)
    if (
        current is None or specialization is None or current.data_source_uid != source_uid or (current.physical_schema != physical_schema) or (current.physical_table_name != physical_table_name) or (specialization.time_index_name != time_index_name) or (tuple(specialization.index_names[1:]) != identity_dimensions) or (not GrantRepository(session).may_access_table(table_uid=table_uid, actor=actor, action="tables.operate_updaters"))
    ):
        session.rollback()
        raise HTTPException(status_code=404, detail="TimeIndexMetaTable not found.")
    if physical.global_max is not None:
        try:
            specialization.index_stats = merge_index_statistics(
                specialization.index_stats,
                {
                    "global_index_progress": {"max": physical.global_max},
                    "index_progress": physical.coordinate_max,
                    "index_min": {},
                },
            )
        except (CatalogInvariantError, IndexStatisticsError) as exc:
            session.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    result = {
        "ok": True,
        "output_table_uid": str(table_uid),
        "multi_index_stats": specialization.index_stats,
    }
    session.commit()
    return result
