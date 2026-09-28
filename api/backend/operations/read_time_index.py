"""Authorize a time-index table tail read before opening a physical source."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_snapshot import PhysicalSnapshotPage
from api.backend.integrations.postgresql_time_index import fetch_postgresql_time_index_tail
from api.backend.persistence.models import MetaTable, MetaTableColumn, TimeIndexTable
from api.backend.persistence.table_queries import TableQueryRepository


def read_time_index_tail(
    *,
    session_factory: sessionmaker[Session],
    data_source_client: DataSourceProvider,
    actor: TrustedActorFacts,
    table_uid: UUID,
    limit: int,
    offset: int,
    ascending: bool,
    dimension_filters: Mapping[str, Sequence[object]] | None,
    columns: Sequence[str] | None,
    authorize_operation: Callable[[TrustedActorFacts, MetaTable], bool],
    physical_fetch: Callable[..., PhysicalSnapshotPage] = fetch_postgresql_time_index_tail,
) -> PhysicalSnapshotPage:
    """Read one visible active time-index table through its current DataSource."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
        specialization = session.get(TimeIndexTable, table_uid)
        if table is None or specialization is None:
            raise CatalogInvariantError("Time-index table does not exist in the actor Environment")
        if not authorize_operation(actor, table):
            raise CatalogInvariantError("Time-index tail operation is not authorized")
        if table.provisioning_status != "active":
            raise CatalogInvariantError("Time-index table is not active")
        known_columns = tuple(
            session.scalars(
                select(MetaTableColumn.name).where(MetaTableColumn.meta_table_uid == table_uid)
            )
        )
        source_uid = table.data_source_uid
        schema = table.physical_schema
        name = table.physical_table_name
        time_column = specialization.time_index_name
        dimensions = tuple(specialization.index_names[1:])

    source = data_source_client.get(
        source_uid,
        organization_uid=actor.organization_uid,
        environment_uid=actor.environment_uid,
    )
    return physical_fetch(
        source=source,
        physical_schema=schema or None,
        physical_table_name=name,
        time_index_name=time_column,
        identity_dimensions=dimensions,
        allowed_columns=known_columns,
        dimension_filters=dimension_filters,
        columns=columns,
        limit=limit,
        offset=offset,
        ascending=ascending,
    )
