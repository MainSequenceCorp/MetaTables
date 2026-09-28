"""Authorize a MetaTable snapshot before obtaining current DataSource material."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_snapshot import (
    PhysicalSnapshotPage,
    fetch_postgresql_table_snapshot,
)
from api.backend.persistence.models import MetaTable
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
    physical_fetch: Callable[..., PhysicalSnapshotPage] = fetch_postgresql_table_snapshot,
) -> PhysicalSnapshotPage:
    """Read one visible, active table after the application's operation rule."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(table_uid=table_uid, actor=actor)
        if table is None:
            raise CatalogInvariantError("MetaTable does not exist in the actor Environment")
        if not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable snapshot operation is not authorized")
        if table.provisioning_status != "active":
            raise CatalogInvariantError("MetaTable is not active")
        data_source_uid = table.data_source_uid
        schema = table.physical_schema
        table_name = table.physical_table_name
    source = data_source_client.get(
        data_source_uid,
        organization_uid=actor.organization_uid,
        environment_uid=actor.environment_uid,
    )
    return physical_fetch(
        source=source,
        physical_schema=schema or None,
        physical_table_name=table_name,
        limit=limit,
        offset=offset,
    )
