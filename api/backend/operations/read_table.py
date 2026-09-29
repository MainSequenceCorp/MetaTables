"""Authorize a MetaTable snapshot before obtaining current DataSource material."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from api.backend.backends.operations import (
    PhysicalSnapshotPage,
    fetch_table_snapshot,
)
from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.persistence.models import MetaTable, MetaTableColumn
from api.backend.persistence.table_queries import TableQueryRepository


def read_table_snapshot(
    *,
    session_factory: sessionmaker[Session],
    data_source_client: DataSourceProvider,
    actor: TrustedActorFacts,
    table_uid: UUID,
    limit: int,
    offset: int,
    authorize_operation: Callable[[TrustedActorFacts, MetaTable], bool],
    physical_fetch: Callable[..., PhysicalSnapshotPage] = fetch_table_snapshot,
) -> PhysicalSnapshotPage:
    """Read one visible, active table after the application's operation rule."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
        if table is None:
            raise CatalogInvariantError("MetaTable does not exist in the catalog")
        if not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable snapshot operation is not authorized")
        if table.provisioning_status != "active":
            raise CatalogInvariantError("MetaTable is not active")
        column_types = dict(session.execute(select(MetaTableColumn.name, MetaTableColumn.data_type)
            .where(MetaTableColumn.meta_table_uid == table_uid)).all())
        data_source_uid = table.data_source_uid
        schema = table.physical_schema
        table_name = table.physical_table_name
    source = data_source_client.get(
        data_source_uid,
    )
    from api.backend.backends.operations import caller_table_source
    with session_factory() as session:
        source = caller_table_source(source, session, actor)
    return physical_fetch(
        source=source,
        physical_schema=schema or None,
        physical_table_name=table_name,
        limit=limit,
        offset=offset,
        column_types=column_types,
    )
