"""Permission-filtered catalog schema graph for MetaTable foreign keys."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable, MetaTableForeignKey, Namespace
from metatables.api.backend.persistence.table_queries import TableQueryRepository

MAX_GRAPH_NODES = 1000
MAX_GRAPH_EDGES = 2000


class SchemaGraphRepository:
    """Traverse only tables visible under the local object predicate."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(
        self,
        *,
        root_uid: UUID,
        actor: TrustedActorFacts,
        depth: int = 1,
        include_incoming: bool = False,
    ) -> dict:
        if type(depth) is not int or not 1 <= depth <= 5:
            raise CatalogInvariantError("Schema graph depth must be 1–5")
        if type(include_incoming) is not bool:
            raise CatalogInvariantError("include_incoming must be a boolean")
        root = TableQueryRepository(self.session).get_visible(table_uid=root_uid, actor=actor)
        if root is None:
            raise CatalogInvariantError("MetaTable does not exist in the catalog")

        visible: dict[UUID, MetaTable] = {root.uid: root}
        frontier: set[UUID] = {root.uid}
        edges: dict[UUID, MetaTableForeignKey] = {}
        visible_uids = select(MetaTable.uid).where(
            GrantRepository.table_access_predicate(actor)
        )
        for _level in range(depth):
            if not frontier:
                break
            edge_scope = [MetaTableForeignKey.source_table_uid.in_(frontier)]
            if include_incoming:
                edge_scope.append(MetaTableForeignKey.target_table_uid.in_(frontier))
            relationships = list(
                self.session.scalars(
                    select(MetaTableForeignKey)
                    .where(
                        or_(*edge_scope),
                        MetaTableForeignKey.source_table_uid.in_(visible_uids),
                        MetaTableForeignKey.target_table_uid.in_(visible_uids),
                    )
                    .order_by(MetaTableForeignKey.uid)
                    .limit(MAX_GRAPH_EDGES + 1)
                )
            )
            if len(relationships) > MAX_GRAPH_EDGES:
                raise CatalogInvariantError("Schema graph exceeds the edge limit")
            candidate_uids = {
                uid
                for relationship in relationships
                for uid in (relationship.source_table_uid, relationship.target_table_uid)
            }
            unseen_uids = candidate_uids - visible.keys()
            if len(visible) + len(unseen_uids) > MAX_GRAPH_NODES:
                raise CatalogInvariantError("Schema graph exceeds the node limit")
            authorized = {
                table.uid: table
                for table in self.session.scalars(
                    select(MetaTable).where(
                        MetaTable.uid.in_(unseen_uids),
                        GrantRepository.table_access_predicate(actor),
                    )
                )
            }
            visible.update(authorized)
            for relationship in relationships:
                if (
                    relationship.source_table_uid in visible
                    and relationship.target_table_uid in visible
                ):
                    edges[relationship.uid] = relationship
            if len(edges) > MAX_GRAPH_EDGES:
                raise CatalogInvariantError("Schema graph exceeds the edge limit")
            frontier = set(authorized)

        namespace_uids = {
            table.namespace_uid for table in visible.values() if table.namespace_uid is not None
        }
        namespace_names = {
            namespace.uid: namespace.name
            for namespace in self.session.scalars(
                select(Namespace).where(Namespace.uid.in_(namespace_uids))
            )
        }
        nodes = [
            {
                "type": "meta_table",
                "table_kind": "time_indexed" if table.kind == "time_index" else "relational",
                "time_indexed": table.kind == "time_index",
                "uid": str(table.uid),
                "identifier": table.identifier,
                "namespace": namespace_names.get(table.namespace_uid),
                "physical_schema": table.physical_schema,
                "physical_table_name": table.physical_table_name,
            }
            for table in sorted(visible.values(), key=lambda item: str(item.uid))
        ]
        payload_edges = [
            {
                "name": edge.name,
                "source_uid": str(edge.source_table_uid),
                "target_uid": str(edge.target_table_uid),
                "source_columns": list(edge.source_columns),
                "target_columns": list(edge.target_columns),
                "on_delete": edge.on_delete,
                "relationship_type": "meta_table_to_meta_table",
            }
            for edge in sorted(edges.values(), key=lambda item: str(item.uid))
        ]
        return {
            "root_uid": str(root.uid),
            "depth": depth,
            "include_incoming": include_incoming,
            "nodes": nodes,
            "edges": payload_edges,
        }
