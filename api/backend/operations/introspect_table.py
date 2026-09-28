"""Persist a current physical shape only for the same authorized binding."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.integrations.data_source_provider import DataSourceProvider
from api.backend.integrations.postgresql_introspection import introspect_postgresql_table
from api.backend.persistence.locking import lock_environment
from api.backend.persistence.models import MetaTable
from api.backend.persistence.table_queries import TableQueryRepository


def introspect_table(
    *,
    session_factory: sessionmaker[Session],
    data_source_client: DataSourceProvider,
    actor: TrustedActorFacts,
    table_uid: UUID,
    authorize_operation: Callable[[TrustedActorFacts, MetaTable], bool],
    physical_introspect: Callable[..., dict[str, Any]] = introspect_postgresql_table,
) -> dict[str, Any]:
    """Inspect one visible table, rechecking its binding before catalog update."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(
            table_uid=table_uid, actor=actor, edit=True
        )
        if table is None or not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable introspection is not authorized")
        binding = (table.data_source_uid, table.physical_schema, table.physical_table_name)

    source = data_source_client.get(
        binding[0],
        organization_uid=actor.organization_uid,
        environment_uid=actor.environment_uid,
    )
    snapshot = physical_introspect(
        source=source,
        physical_schema=binding[1] or None,
        physical_table_name=binding[2],
    )

    with session_factory() as session, session.begin():
        lock_environment(session, actor.environment_uid)
        table = TableQueryRepository(session).get_visible(
            table_uid=table_uid, actor=actor, edit=True
        )
        if table is None or not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable introspection is no longer authorized")
        current_binding = (
            table.data_source_uid,
            table.physical_schema,
            table.physical_table_name,
        )
        if current_binding != binding:
            raise CatalogInvariantError("MetaTable physical binding changed during introspection")
        table.introspection_snapshot = snapshot
        session.flush()
    return snapshot
