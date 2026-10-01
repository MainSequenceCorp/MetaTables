"""Permission-filtered dependency priorities for an update node."""

from __future__ import annotations

from collections import deque
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import MetaTable, UpdateDependency, UpdateNode


def dependency_priority_rows(
    session: Session, *, root_uid: UUID, actor: TrustedActorFacts
) -> list[dict] | None:
    """Return visible upstream nodes, ordered by longest distance from root.

    A hidden node also cuts traversal through that node. This prevents a graph
    read from revealing updates whose output tables the actor cannot view.
    ``None`` means the root itself is unavailable to the actor.
    """
    visible = {
        node.uid: (node, table)
        for node, table in session.execute(
            select(UpdateNode, MetaTable)
            .join(MetaTable, MetaTable.uid == UpdateNode.output_table_uid)
            .where(GrantRepository.table_access_predicate(actor))
        )
    }
    if root_uid not in visible:
        return None

    edges = session.execute(
        select(UpdateDependency.update_uid, UpdateDependency.upstream_update_uid).where(
            UpdateDependency.update_uid.in_(visible),
            UpdateDependency.upstream_update_uid.in_(visible),
        )
    )
    upstream: dict[UUID, set[UUID]] = {}
    for child_uid, parent_uid in edges:
        upstream.setdefault(child_uid, set()).add(parent_uid)

    reachable = {root_uid}
    frontier = [root_uid]
    while frontier:
        current = frontier.pop()
        for parent_uid in upstream.get(current, ()):
            if parent_uid not in reachable:
                reachable.add(parent_uid)
                frontier.append(parent_uid)

    indegree = {uid: 0 for uid in reachable}
    for child_uid in reachable:
        for parent_uid in upstream.get(child_uid, ()):
            if parent_uid in indegree:
                indegree[parent_uid] += 1
    depth = {root_uid: 0}
    ready = deque([root_uid])
    processed = 0
    while ready:
        child_uid = ready.popleft()
        processed += 1
        for parent_uid in upstream.get(child_uid, ()):
            if parent_uid not in indegree:
                continue
            depth[parent_uid] = max(depth.get(parent_uid, 0), depth[child_uid] + 1)
            indegree[parent_uid] -= 1
            if indegree[parent_uid] == 0:
                ready.append(parent_uid)
    if processed != len(reachable):
        # Existing corrupt cycles must not return a misleading partial schedule.
        raise ValueError("Update dependency graph contains a cycle")

    max_depth = max(depth.values(), default=0)
    result = []
    for uid in sorted(reachable - {root_uid}, key=lambda value: (depth[value], str(value))):
        node, table = visible[uid]
        class_path = node.build_configuration.get("table_updater_class_import_path")
        class_name = (
            class_path.get("qualname")
            if isinstance(class_path, dict) and isinstance(class_path.get("qualname"), str)
            else "TimeIndexTableUpdate"
        )
        result.append(
            {
                "source_class_name": class_name,
                "uid": str(uid),
                "update_node_uid": str(uid),
                "time_index_table_update_uid": str(uid),
                "update_hash": node.update_hash,
                "depth": depth[uid],
                "update_priority": max_depth - depth[uid],
                "number_of_upstreams": 1,
                "output_table_physical_table_name": table.physical_table_name,
                "data_source_id": None,
                "data_source_uid": str(table.data_source_uid),
                "node_type": "time_index_table_update",
                "output_table_uid": str(table.uid),
                "output_table_type": "timeindexmetatable",
                "build_configuration": node.build_configuration,
            }
        )
    return result
