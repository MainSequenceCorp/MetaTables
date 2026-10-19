"""Authorize a time-index table tail read before opening a physical source."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.backend.backends.operations import PhysicalSnapshotPage, fetch_time_index_tail
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.persistence.models import MetaTable, MetaTableColumn, TimeIndexTable
from metatables.api.backend.persistence.table_queries import TableQueryRepository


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
    physical_fetch: Callable[..., PhysicalSnapshotPage] = fetch_time_index_tail,
) -> PhysicalSnapshotPage:
    """Read one visible active time-index table through its current DataSource."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor, action="tables.get_data")
        specialization = session.get(TimeIndexTable, table_uid)
        if table is None or specialization is None:
            raise CatalogInvariantError("Time-index table does not exist in the catalog")
        if not authorize_operation(actor, table):
            raise CatalogInvariantError("Time-index tail operation is not authorized")
        if table.provisioning_status != "active":
            raise CatalogInvariantError("Time-index table is not active")
        known_columns = tuple(
            session.scalars(
                select(MetaTableColumn.name).where(MetaTableColumn.meta_table_uid == table_uid)
            )
        )
        column_types = dict(session.execute(select(MetaTableColumn.name, MetaTableColumn.data_type)
            .where(MetaTableColumn.meta_table_uid == table_uid)).all())
        source_uid = table.data_source_uid
        schema = table.physical_schema
        name = table.physical_table_name
        time_column = specialization.time_index_name
        dimensions = tuple(specialization.index_names[1:])

    source = data_source_client.get(
        source_uid,
    )
    from metatables.api.backend.backends.operations import caller_table_source
    with session_factory() as session:
        source = caller_table_source(source, session, actor, table_uid=table_uid)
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
            column_types=column_types,
            ascending=ascending,
        )
