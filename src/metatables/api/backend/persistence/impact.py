"""Impact pre-flight: what an action on a table reaches and whether the caller may do it.

One planner serves the read-only preview and the confirmed cascade delete, so the
two cannot disagree (ADR 0016). The database still enforces every rule when the
action runs; this module only reads the catalog and the recorded cascade targets.

The catalog can be far from the API, so each statement is a round trip. Read in
sets: never send a statement per table, edge or level of the graph (issue 136).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, union_all
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    DataSource,
    MetaTable,
    MetaTableForeignKey,
    Namespace,
    SQLTablePolicy,
    UpdateNode,
    UpdateTableDependency,
)
from metatables.api.backend.persistence.table_queries import TableQueryRepository

ACTIONS = ("delete_rows", "update_keys", "drop_table")
MAX_IMPACT_NODES = 1000
ROW_EFFECTS = {
    ("delete_rows", "cascade"): "cascade_delete",
    ("update_keys", "cascade"): "cascade_update",
    ("delete_rows", "set null"): "set_null",
    ("update_keys", "set null"): "set_null",
    ("delete_rows", "set default"): "set_default",
    ("update_keys", "set default"): "set_default",
}


@dataclass(frozen=True)
class DropOptions:
    delete_referencing_meta_tables: bool = True
    delete_referencing_time_index_meta_tables: bool = True
    override_schema_management_protection: bool = False


@dataclass(frozen=True)
class Blocker:
    code: str
    message: str
    node: str | None = None
    # The status the confirmed action answers with when this is its first blocker.
    status: int = 409

    def payload(self):
        return {"code": self.code, "message": self.message, "node": self.node}


class ImpactPlanner:
    def __init__(self, session: Session, actor: TrustedActorFacts) -> None:
        self.session = session
        self.actor = actor

    def drop_closure(self, root_uid: UUID, options: DropOptions, *, lock: bool = False):
        """Tables a confirmed cascade delete removes, every reason it may not, and those
        of the tables the caller may delete."""
        dependents = self._dependents()
        planned, frontier = {root_uid}, {root_uid}
        while frontier:
            frontier = {uid for target in frontier for uid in dependents[target]} - planned
            planned.update(frontier)
            if len(planned) > MAX_IMPACT_NODES:
                raise CatalogInvariantError("Impact graph exceeds the node limit")
        query = select(MetaTable).where(MetaTable.uid.in_(planned))
        rows = tuple(self.session.scalars(query.with_for_update() if lock else query))
        editable = self._uids(planned, action="tables.delete")
        if len(rows) != len(planned):
            return rows, [Blocker("table_not_found", "MetaTable not found.", status=404)], editable
        blockers = []
        for row in rows:
            node = str(row.uid)
            if row.uid not in editable:
                blockers.append(
                    Blocker("table_not_writable", "An affected MetaTable was not found.", node, 404)
                )
            if row.uid != root_uid and not (
                options.delete_referencing_time_index_meta_tables
                if row.kind == "time_index"
                else options.delete_referencing_meta_tables
            ):
                blockers.append(
                    Blocker(
                        "retained_referencing_table",
                        "Deletion is blocked by a retained referencing table.",
                        node,
                    )
                )
            alembic = row.schema_management_mode == "alembic_managed"
            if alembic and not options.override_schema_management_protection:
                blockers.append(
                    Blocker(
                        "alembic_protection", "Alembic protection requires explicit override.", node
                    )
                )
            if row.protect_from_deletion and not alembic:
                blockers.append(
                    Blocker(
                        "deletion_protected",
                        "An affected MetaTable is protected from deletion.",
                        node,
                    )
                )
        return rows, blockers, editable

    def plan(self, root_uid: UUID, action: str, options: DropOptions = DropOptions()) -> dict:
        if action not in ACTIONS:
            raise CatalogInvariantError(f"Impact action must be one of {', '.join(ACTIONS)}")
        root = TableQueryRepository(self.session).get_visible(table_uid=root_uid, actor=self.actor)
        if root is None:
            raise CatalogInvariantError("MetaTable does not exist in the catalog")
        graph = _Graph(self, root)
        if action == "drop_table":
            graph.drop(options)
        else:
            graph.rows(action)
        graph.readers()
        return graph.payload(action)

    def _dependents(self) -> defaultdict[UUID, set[UUID]]:
        """By table, the tables a drop of it takes along: those with a foreign key to it
        and those it is the Alembic version table of. One statement at any depth."""
        query = union_all(
            select(MetaTableForeignKey.source_table_uid, MetaTableForeignKey.target_table_uid),
            select(MetaTable.uid, MetaTable.alembic_version_meta_table_uid).where(
                MetaTable.alembic_version_meta_table_uid.is_not(None)
            ),
        )
        dependents = defaultdict(set)
        for dependent, target in self.session.execute(query):
            dependents[target].add(dependent)
        return dependents

    def _uids(self, uids, *, action="tables.get"):
        if not uids:
            return set()
        return set(
            self.session.scalars(
                select(MetaTable.uid).where(
                    MetaTable.uid.in_(uids),
                    GrantRepository.table_access_predicate(self.actor, action),
                )
            )
        )


class _Graph:
    def __init__(self, planner: ImpactPlanner, root: MetaTable) -> None:
        self.planner = planner
        self.session = planner.session
        self.root = root
        self.nodes: dict[str, dict] = {}
        self.edges: list[dict] = []
        self.blockers: list[Blocker] = []
        # The caller was shown the root, so it is loaded and visible.
        self.tables: dict[UUID, MetaTable] = {root.uid: root}
        space = self.session.get(Namespace, root.namespace_uid) if root.namespace_uid else None
        self.namespaces: dict[UUID, str] = {space.uid: space.name} if space else {}
        self.visible: set[UUID] = {root.uid}
        self.hidden: dict[UUID, str] = {}
        self.writable: set[UUID] = set()
        # The catalog shares the runtime database. SQLite has one schema and its
        # authorizer matches table names only.
        sqlite = self.session.get_bind().dialect.name == "sqlite"
        self.key = (lambda schema, table: table) if sqlite else (lambda schema, table: (schema, table))

    def load(self, uids) -> None:
        missing = set(uids) - set(self.tables)
        if missing:
            self.tables.update(
                {row.uid: row for row in self.session.scalars(select(MetaTable).where(MetaTable.uid.in_(missing)))}
            )
            spaces = {self.tables[uid].namespace_uid for uid in missing if uid in self.tables} - {None, *self.namespaces}
            if spaces:
                self.namespaces.update({uid: name for uid, name in self.session.execute(
                    select(Namespace.uid, Namespace.name).where(Namespace.uid.in_(spaces)))})
            self.visible |= self.planner._uids(missing)

    def table(self, uid: UUID, effect: str | None = None) -> str:
        self.load({uid})
        if uid in self.visible:
            node_id = str(uid)
            node = self.nodes.setdefault(node_id, self._table_node(self.tables[uid]))
        else:
            node_id = self.hidden.setdefault(uid, f"hidden:{len(self.hidden) + 1}")
            node = self.nodes.setdefault(
                node_id, {"id": node_id, "type": "hidden", "effects": [], "can_write": False}
            )
        if len(self.nodes) > MAX_IMPACT_NODES:
            raise CatalogInvariantError("Impact graph exceeds the node limit")
        if effect and effect not in node["effects"]:
            node["effects"].append(effect)
        return node_id

    def _table_node(self, table: MetaTable) -> dict:
        return {
            "id": str(table.uid),
            "type": "meta_table",
            "uid": str(table.uid),
            "identifier": table.identifier,
            "namespace": self.namespaces.get(table.namespace_uid),
            "table_kind": "time_indexed" if table.kind == "time_index" else "relational",
            "physical_schema": table.physical_schema,
            "physical_table_name": table.physical_table_name,
            "effects": [],
            "can_write": table.uid in self.writable,
        }

    def relation(self, schema: str, table: str, effect: str) -> str:
        node_id = f"relation:{schema}.{table}"
        node = self.nodes.setdefault(
            node_id,
            {
                "id": node_id,
                "type": "relation",
                "physical_schema": schema,
                "physical_table_name": table,
                "effects": [],
                "can_write": False,
            },
        )
        if effect not in node["effects"]:
            node["effects"].append(effect)
        return node_id

    def drop(self, options: DropOptions) -> None:
        rows, self.blockers, editable = self.planner.drop_closure(self.root.uid, options)
        uids = {row.uid for row in rows}
        self.visible |= self.planner._uids(uids - self.visible)
        self.tables.update((row.uid, row) for row in rows)
        for row in rows:
            self.table(row.uid, "drop")
            if row.alembic_version_meta_table_uid in uids:
                self.edges.append(
                    self._edge(row.uid, row.alembic_version_meta_table_uid, "alembic_version", "drop")
                )
        for key in self.session.scalars(
            select(MetaTableForeignKey).where(MetaTableForeignKey.target_table_uid.in_(uids))
        ):
            edge = self._edge(key.source_table_uid, key.target_table_uid, "foreign_key", "drop")
            edge.update(name=key.name, on_delete=key.on_delete)
            self.edges.append(edge)
        # Dropping needs an edit grant on every table; database privileges do not apply.
        for node in self.nodes.values():
            if node["type"] == "meta_table":
                node["can_write"] = UUID(node["id"]) in editable
        # Hidden tables appear only as opaque nodes; never name them in blockers.
        self.blockers = [
            Blocker(b.code, b.message, self._public(b.node), b.status) for b in self.blockers
        ]

    def rows(self, action: str) -> None:
        source = self.session.get(DataSource, self.root.data_source_uid)
        # Without a catalog row the database still enforces the access mode.
        read_write = source is None or source.storage_access_mode == "read_write"
        by_key = {
            self.key(policy.schema_name or "main", policy.table_name): policy
            for policy in self.session.scalars(
                select(SQLTablePolicy)
                .join(MetaTable, MetaTable.uid == SQLTablePolicy.table_uid)
                .where(MetaTable.data_source_uid == self.root.data_source_uid)
            )
        }
        policies = {policy.table_uid: policy for policy in by_key.values()}
        # A table's write is its own grant; foreign keys that reference it never change it.
        editable = self.planner._uids({self.root.uid, *policies}, action="tables.update_data")
        self.writable = {
            uid
            for uid, policy in policies.items()
            if read_write and policy.writable and uid in editable
        }
        # Policies store the resolved schema; the table's own schema may be empty.
        root_policy = policies.get(self.root.uid)
        root_key = root_policy and self.key(root_policy.schema_name or "main", root_policy.table_name)

        # Everything the action reaches is known, and loaded, before the first node is built.
        cascades = self._cascades(by_key, root_key, action)
        affected = {self.root.uid} | {child.table_uid for *_, child in cascades if child}
        restricting = []
        if action == "delete_rows":
            restricting = list(
                self.session.scalars(
                    select(MetaTableForeignKey).where(
                        MetaTableForeignKey.target_table_uid.in_(affected),
                        MetaTableForeignKey.on_delete.in_(("restrict", "no action")),
                    )
                )
            )
        self.load(affected | {key.source_table_uid for key in restricting})

        root_id = self.table(self.root.uid, "delete" if action == "delete_rows" else "update")
        if not read_write:
            self.blockers.append(
                Blocker("data_source_read_only", "The DataSource does not accept writes.")
            )
        node_ids = []
        for cause, target, effect, child in cascades:
            row_effect = "delete" if effect == "cascade_delete" else "update"
            if child is None:
                child_id = self.relation(target["schema"], target["table"], row_effect)
            else:
                child_id = self.table(child.table_uid, row_effect)
            node_ids.append(child_id)
            edge = {
                "source": child_id,
                "target": root_id if cause is None else node_ids[cause],
                "kind": "foreign_key",
                "effect": effect,
                "on_delete": target["on_delete"],
                "on_update": target["on_update"],
            }
            if edge not in self.edges:
                self.edges.append(edge)
        for key in restricting:
            edge = self._edge(key.source_table_uid, key.target_table_uid, "foreign_key", "restrict")
            edge.update(name=key.name, on_delete=key.on_delete)
            self.edges.append(edge)
        if self.root.uid not in editable:
            self.blockers.append(
                Blocker("table_not_writable", "You cannot write this table.", root_id)
            )
        elif root_policy is None or not root_policy.writable:
            self.blockers.append(
                Blocker("writes_unsupported", "This table does not accept writes.", root_id)
            )

    def _cascades(self, by_key: dict, root_key, action: str) -> list[tuple]:
        """Each effect the action sets off, as (index of the effect that caused it or None
        for the root, recorded target, effect, the referencing table's policy or None).

        Walks policies already read, so it sends no statement.
        """
        found, seen = [], set()
        queue = [(root_key, None, action)]
        while queue:
            key, cause, operation = queue.pop()
            if (key, operation) in seen:
                continue
            seen.add((key, operation))
            policy = by_key.get(key)
            for target in (policy.cascade_targets or ()) if policy else ():
                action_name = target["on_delete" if operation == "delete_rows" else "on_update"]
                effect = ROW_EFFECTS.get((operation, action_name))
                if effect is None:
                    continue
                child_key = self.key(target["schema"], target["table"])
                # The referencing table's own foreign key authorizes these effects.
                found.append((cause, target, effect, by_key.get(child_key)))
                following = "delete_rows" if effect == "cascade_delete" else "update_keys"
                queue.append((child_key, len(found) - 1, following))
        return found

    def readers(self) -> None:
        affected = {
            uid
            for uid in self.tables
            if uid in self.visible and self.nodes.get(str(uid), {}).get("effects")
        }
        rows = self.session.execute(
            select(UpdateTableDependency.update_uid, UpdateTableDependency.upstream_table_uid, UpdateNode.output_table_uid)
            .join(UpdateNode, UpdateNode.uid == UpdateTableDependency.update_uid)
            .where(UpdateTableDependency.upstream_table_uid.in_(affected))
        ).all()
        visible = self.planner._uids({output for _, _, output in rows})
        for update_uid, upstream, output in rows:
            if output not in visible:
                continue
            node_id = f"update:{update_uid}"
            self.nodes.setdefault(
                node_id,
                {
                    "id": node_id,
                    "type": "update",
                    "uid": str(update_uid),
                    "output_table_uid": str(output),
                    "effects": ["input_changed"],
                    "can_write": None,
                },
            )
            self.edges.append(
                {"source": str(upstream), "target": node_id, "kind": "reads", "effect": "reads"}
            )

    def _edge(self, source: UUID, target: UUID, kind: str, effect: str) -> dict:
        return {"source": self.table(source), "target": self.table(target), "kind": kind, "effect": effect}

    def _public(self, node: str | None) -> str | None:
        if node is None:
            return None
        return self.hidden.get(UUID(node), node)

    def payload(self, action: str) -> dict:
        return {
            "root_uid": str(self.root.uid),
            "action": action,
            "allowed": not self.blockers,
            "nodes": sorted(self.nodes.values(), key=lambda node: (node["type"], node["id"])),
            "edges": self.edges,
            "blockers": [blocker.payload() for blocker in self.blockers],
        }
