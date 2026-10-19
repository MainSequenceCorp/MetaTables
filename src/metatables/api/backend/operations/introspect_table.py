"""Persist a current physical shape only for the same authorized binding."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from metatables.api.backend.backends.operations import introspect_physical_table
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import DataSourceProvider
from metatables.api.backend.persistence.locking import lock_catalog
from metatables.api.backend.persistence.models import DataSource, MetaTable
from metatables.api.backend.persistence.table_queries import TableQueryRepository


def introspect_table(
    *,
    session_factory: sessionmaker[Session],
    data_source_client: DataSourceProvider,
    actor: TrustedActorFacts,
    table_uid: UUID,
    authorize_operation: Callable[[TrustedActorFacts, MetaTable], bool],
    physical_introspect: Callable[..., dict[str, Any]] = introspect_physical_table,
) -> dict[str, Any]:
    """Inspect one visible table, rechecking its binding before catalog update."""
    with session_factory() as session:
        table = TableQueryRepository(session).get_visible(
            table_uid=table_uid, actor=actor, action="tables.update"
        )
        if table is None or not authorize_operation(actor, table):
            raise CatalogInvariantError("MetaTable introspection is not authorized")
        binding = (table.data_source_uid, table.physical_schema, table.physical_table_name)
        source_row = session.get(DataSource, table.data_source_uid)
        external = source_row is not None and not source_row.is_runtime
        imported = external or bool((table.introspection_snapshot or {}).get("relation_kind"))

    source = data_source_client.get(
        binding[0],
        purpose="relation_inspection",
    )
    if imported:
        from metatables.api.backend.backends.registry import backend_for
        from metatables.api.backend.backends.relation_tables import RelationContext

        tables = backend_for(source).tables
        with session_factory() as session:
            context = tables.context_for_catalog(session, RelationContext.start())
        snapshot = tables.introspect_relations(
            schema=binding[1],
            names=[binding[2]],
            context=context,
            external=external,
        )[binding[2]]
    else:
        snapshot = physical_introspect(
            source=source,
            physical_schema=binding[1] or None,
            physical_table_name=binding[2],
        )

    with (
        session_factory() as session,
        session.begin_nested() if session.in_transaction() else session.begin(),
    ):
        lock_catalog(session)
        table = TableQueryRepository(session).get_visible(
            table_uid=table_uid, actor=actor, action="tables.update"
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
        if imported:
            from metatables.api.backend.operations.import_relations import refresh_snapshot

            refresh_snapshot(session, table, snapshot, actor)
        table.introspection_snapshot = snapshot
        session.flush()
    return snapshot
