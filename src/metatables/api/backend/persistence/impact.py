"""Impact pre-flight: what an action on a table reaches and whether the caller may do it.

One planner serves the read-only preview and the confirmed cascade delete, so the
two cannot disagree (ADR 0016). The database still enforces every rule when the
action runs; this module only reads the catalog and the recorded cascade targets.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import restrict_cascading_writes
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
        """Tables a confirmed cascade delete removes, and every reason it may not."""
        planned = {root_uid}
        while True:
            related = set(
                self.session.scalars(
                    select(MetaTableForeignKey.source_table_uid).where(
                        MetaTableForeignKey.target_table_uid.in_(planned)
                    )
                )
            )
            related.update(
                self.session.scalars(
                    select(MetaTable.uid).where(MetaTable.alembic_version_meta_table_uid.in_(planned))
                )
            )
            remaining = related - planned
            if not remaining:
                break
            planned.update(remaining)
            if len(planned) > MAX_IMPACT_NODES:
                raise CatalogInvariantError("Impact graph exceeds the node limit")
        query = select(MetaTable).where(MetaTable.uid.in_(planned))
        rows = tuple(self.session.scalars(query.with_for_update() if lock else query))
        if len(rows) != len(planned):
            return rows, [Blocker("table_not_found", "MetaTable not found.", status=404)]
        editable = self._uids(planned, edit=True)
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
        return rows, blockers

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

    def _uids(self, uids, *, edit=False):
        return set(
            self.session.scalars(
                select(MetaTable.uid).where(
                    MetaTable.uid.in_(uids),
                    GrantRepository.table_access_predicate(self.actor, edit=edit),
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
        self.tables: dict[UUID, MetaTable] = {}
        self.visible: set[UUID] = set()
        self.hidden: dict[UUID, str] = {}
        source = self.session.get(DataSource, root.data_source_uid)
        # Without a catalog row the database still enforces the access mode.
        self.read_write = source is None or source.storage_access_mode == "read_write"
        # The catalog shares the runtime database. SQLite has one schema and its
        # authorizer matches table names only.
        sqlite = self.session.get_bind().dialect.name == "sqlite"
        self.key = (lambda schema, table: table) if sqlite else (lambda schema, table: (schema, table))
        self.policies = {
            self.key(policy.schema_name or "main", policy.table_name): policy
            for policy in self.session.scalars(
                select(SQLTablePolicy)
                .join(MetaTable, MetaTable.uid == SQLTablePolicy.table_uid)
                .where(MetaTable.data_source_uid == root.data_source_uid)
            )
        }
        self.database_writable = self._database_writable()

    def _database_writable(self):
        """The caller's write after cascade narrowing; same rule as plan() (ADR 0007)."""
        uids = {policy.table_uid for policy in self.policies.values()}
        editable = self.planner._uids(uids, edit=True)
        privileges = {
            ("caller", key, None, True)
            for key, policy in self.policies.items()
            if self.read_write and policy.writable and policy.table_uid in editable
        }
        cascades = {
            key: {self.key(t["schema"], t["table"]) for t in policy.cascade_targets or ()}
            for key, policy in self.policies.items()
        }
        kept = restrict_cascading_writes(
            {"caller": {"login": "caller"}},
            [],
            privileges,
            cascades,
            key=lambda key, _: key,
        )
        return {self.policies[key].table_uid for _, key, _, allowed in kept if allowed}

    def load(self, uids) -> None:
        missing = set(uids) - set(self.tables)
        if missing:
            self.tables.update(
                {row.uid: row for row in self.session.scalars(select(MetaTable).where(MetaTable.uid.in_(missing)))}
            )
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
        namespace = self.session.get(Namespace, table.namespace_uid) if table.namespace_uid else None
        return {
            "id": str(table.uid),
            "type": "meta_table",
            "uid": str(table.uid),
            "identifier": table.identifier,
            "namespace": namespace.name if namespace else None,
            "table_kind": "time_indexed" if table.kind == "time_index" else "relational",
            "physical_schema": table.physical_schema,
            "physical_table_name": table.physical_table_name,
            "effects": [],
            "can_write": table.uid in self.database_writable,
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
        rows, self.blockers = self.planner.drop_closure(self.root.uid, options)
        uids = {row.uid for row in rows}
        self.load(uids)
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
        editable = self.planner._uids(uids, edit=True)
        for node in self.nodes.values():
            if node["type"] == "meta_table":
                node["can_write"] = UUID(node["id"]) in editable
        # Hidden tables appear only as opaque nodes; never name them in blockers.
        self.blockers = [
            Blocker(b.code, b.message, self._public(b.node), b.status) for b in self.blockers
        ]

    def rows(self, action: str) -> None:
        root_effect = "delete" if action == "delete_rows" else "update"
        root_id = self.table(self.root.uid, root_effect)
        policies = {policy.table_uid: policy for policy in self.policies.values()}
        # Policies store the resolved schema; the table's own schema may be empty.
        root_policy = policies.get(self.root.uid)
        root_key = root_policy and self.key(root_policy.schema_name or "main", root_policy.table_name)
        if not self.read_write:
            self.blockers.append(
                Blocker("data_source_read_only", "The DataSource does not accept writes.")
            )
        affected = {self.root.uid}
        queue, seen = [(root_key, root_id, action)], set()
        while queue:
            key, node_id, operation = queue.pop()
            if (key, operation) in seen:
                continue
            seen.add((key, operation))
            policy = self.policies.get(key)
            for target in (policy.cascade_targets or ()) if policy else ():
                action_name = target["on_delete" if operation == "delete_rows" else "on_update"]
                effect = ROW_EFFECTS.get((operation, action_name))
                if effect is None:
                    continue
                child_key = self.key(target["schema"], target["table"])
                row_effect = "delete" if effect == "cascade_delete" else "update"
                child = self.policies.get(child_key)
                if child is None:
                    child_id = self.relation(target["schema"], target["table"], row_effect)
                    self.blockers.append(
                        Blocker(
                            "cascade_target_unregistered",
                            "A foreign-key action modifies a table MetaTables does not manage.",
                            child_id,
                        )
                    )
                else:
                    affected.add(child.table_uid)
                    child_id = self.table(child.table_uid, row_effect)
                edge = {
                    "source": child_id,
                    "target": node_id,
                    "kind": "foreign_key",
                    "effect": effect,
                    "on_delete": target["on_delete"],
                    "on_update": target["on_update"],
                }
                if edge not in self.edges:
                    self.edges.append(edge)
                queue.append(
                    (child_key, child_id, "delete_rows" if effect == "cascade_delete" else "update_keys")
                )
        if action == "delete_rows":
            for key in self.session.scalars(
                select(MetaTableForeignKey).where(
                    MetaTableForeignKey.target_table_uid.in_(affected),
                    MetaTableForeignKey.on_delete.in_(("restrict", "no action")),
                )
            ):
                edge = self._edge(key.source_table_uid, key.target_table_uid, "foreign_key", "restrict")
                edge.update(name=key.name, on_delete=key.on_delete)
                self.edges.append(edge)
        editable = self.planner._uids(affected, edit=True)
        for uid in sorted(affected, key=str):
            node_id = self.table(uid)
            policy = policies.get(uid)
            if uid not in editable:
                code, message = "table_not_writable", "You cannot write an affected table."
            elif policy is None or not policy.writable:
                code, message = "writes_unsupported", "An affected table does not accept writes."
            elif uid not in self.database_writable and uid != self.root.uid:
                code, message = "cascade_target_not_writable", "A cascade reaches a table you cannot write."
            else:
                continue
            self.blockers.append(Blocker(code, message, node_id))
        if self.root.uid not in self.database_writable and not self.blockers:
            # Write is all-or-nothing: another action of this table's keys may reach further.
            self.blockers.append(
                Blocker(
                    "cascade_target_not_writable",
                    "Another foreign-key action on this table reaches a table you cannot write.",
                    root_id,
                )
            )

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
