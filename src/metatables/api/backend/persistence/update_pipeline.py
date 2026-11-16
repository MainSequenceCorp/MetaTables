"""Read-only data flow through visible tables and registered update dependencies."""

from collections import defaultdict
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.memberships import names_by_table
from metatables.api.backend.persistence.models import (
    MetaTable,
    UpdateDependency,
    UpdateDetails,
    UpdateNode,
    UpdateTableDependency,
)

MAX_PIPELINE_NODES = 500
MAX_PIPELINE_EDGES = 2000


def table_update_pipeline(
    session: Session, *, table_uid: UUID, actor: TrustedActorFacts,
    direction: Literal["upstream", "downstream", "both"] = "both",
    update_uid: UUID | None = None,
) -> dict:
    """Trace inputs and consumers separately; hidden tables also cut traversal.

    Edges describe registered links, never relationships inferred from priority,
    configuration text or foreign keys. Only compact catalog metadata is returned.
    """
    tables = {
        row.uid: row
        for row in session.execute(
            select(MetaTable.uid, MetaTable.physical_table_name, MetaTable.identifier,
                   MetaTable.kind)
            .where(GrantRepository.table_access_predicate(actor))
        )
    }
    if table_uid not in tables:
        raise CatalogInvariantError("MetaTable does not exist in the catalog")
    updates = {
        row.uid: row
        for row in session.execute(
            select(UpdateNode.uid, UpdateNode.output_table_uid, UpdateNode.update_hash,
                   UpdateNode.build_configuration, UpdateDetails.active_update_status,
                   UpdateDetails.last_update, UpdateDetails.execution_run_uid)
            .outerjoin(UpdateDetails, UpdateDetails.update_uid == UpdateNode.uid)
            .where(UpdateNode.output_table_uid.in_(tables))
        )
    }
    if update_uid is not None and (
        update_uid not in updates or updates[update_uid].output_table_uid != table_uid
    ):
        raise CatalogInvariantError("TimeIndexTableUpdate does not exist for this table")
    def table_id(uid):
        return f"table:{uid}"

    def update_id(uid):
        return f"update:{uid}"
    edges = [(update_id(row.uid), table_id(row.output_table_uid), "writes")
             for row in updates.values()]
    edges.extend(
        (update_id(row.upstream_update_uid), update_id(row.update_uid), "depends_on")
        for row in session.execute(select(UpdateDependency).where(
            UpdateDependency.update_uid.in_(updates),
            UpdateDependency.upstream_update_uid.in_(updates),
        )).scalars()
    )
    edges.extend(
        (table_id(row.upstream_table_uid), update_id(row.update_uid), "reads")
        for row in session.execute(select(UpdateTableDependency).where(
            UpdateTableDependency.update_uid.in_(updates),
            UpdateTableDependency.upstream_table_uid.in_(tables),
        )).scalars()
    )
    incoming, outgoing = defaultdict(set), defaultdict(set)
    for source, target, _kind in edges:
        outgoing[source].add(target)
        incoming[target].add(source)
    root_id = update_id(update_uid) if update_uid is not None else table_id(table_uid)
    selected = {root_id}
    directions = {"upstream": (incoming,), "downstream": (outgoing,), "both": (incoming, outgoing)}
    for adjacency in directions[direction]:
        starts = {root_id}
        if adjacency is outgoing and update_uid is None:
            # Consumers can depend on the table's producer instead of reading
            # the table directly. Keep those producers as connecting context;
            # their own upstream inputs are never traversed in this direction.
            starts.update(update_id(row.uid) for row in updates.values()
                          if row.output_table_uid == table_uid
                          and outgoing[update_id(row.uid)] - {root_id})
            selected.update(starts)
        visited, frontier = set(starts), sorted(starts)
        while frontier:
            for neighbour in sorted(adjacency[frontier.pop()]):
                if neighbour not in visited:
                    visited.add(neighbour)
                    selected.add(neighbour)
                    frontier.append(neighbour)
                    if len(selected) > MAX_PIPELINE_NODES:
                        raise CatalogInvariantError("Update pipeline exceeds the node limit")
    # Include each reachable producer's output so its written data stays inspectable.
    selected.update(table_id(row.output_table_uid) for row in updates.values()
                    if update_id(row.uid) in selected
                    and not (direction == "upstream" and row.uid == update_uid))
    if len(selected) > MAX_PIPELINE_NODES:
        raise CatalogInvariantError("Update pipeline exceeds the node limit")
    selected_edges = sorted(set(edge for edge in edges
                                if edge[0] in selected and edge[1] in selected))
    if len(selected_edges) > MAX_PIPELINE_EDGES:
        raise CatalogInvariantError("Update pipeline exceeds the edge limit")
    nodes = []
    shown = [uid for uid in tables if table_id(uid) in selected]
    shown += [row.output_table_uid for uid, row in updates.items() if update_id(uid) in selected]
    namespaces = names_by_table(session, dict.fromkeys(shown))
    for uid, row in tables.items():
        if table_id(uid) in selected:
            nodes.append({"id": table_id(uid), "uid": str(uid),
                          "kind": "time_index_table" if row.kind == "time_index" else "table",
                          "label": row.physical_table_name or row.identifier or str(uid),
                          "namespaces": namespaces[uid], "status": None, "last_update": None})
    for uid, row in updates.items():
        if update_id(uid) in selected:
            path = row.build_configuration.get("table_updater_class_import_path", {})
            name = path.get("qualname") if isinstance(path, dict) else None
            if not isinstance(name, str):
                name = None
            nodes.append({"id": update_id(uid), "uid": str(uid), "kind": "update",
                          "label": name or row.update_hash, "update_hash": row.update_hash,
                          "output_table_uid": str(row.output_table_uid),
                          "namespaces": namespaces[row.output_table_uid],
                          "status": row.active_update_status, "last_update": row.last_update,
                          "latest_run_uid": str(row.execution_run_uid) if row.execution_run_uid else None})
    return {"root_id": root_id, "nodes": sorted(nodes, key=lambda node: node["id"]),
            "edges": [{"source": source, "target": target, "kind": kind}
                      for source, target, kind in selected_edges]}
