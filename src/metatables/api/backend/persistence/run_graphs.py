"""Historical topology and lifecycle extensions for existing UpdateRun records."""

import json
from copy import deepcopy
from datetime import timezone
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.memberships import names_by_table
from metatables.api.backend.persistence.models import (
    MetaTable,
    Namespace,
    UpdateDependency,
    UpdateNode,
    UpdateRun,
    UpdateRunGraph,
    UpdateTableDependency,
    utc_now,
)

MAX_NODES = 500
MAX_EDGES = 2000
MAX_SNAPSHOT_BYTES = 1024 * 1024
SUCCESS = {"succeeded", "skipped"}


def fingerprint(update_uid, actor, payload):
    body = {"update_uid": str(update_uid), "actor": str(actor.user_uid), **payload}
    return sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def updater_label(update):
    """The updater's class name, as graphs and run history label it; its hash otherwise."""
    path = update.build_configuration.get("table_updater_class_import_path", {})
    label = path.get("qualname") if isinstance(path, dict) else None
    return label if isinstance(label, str) else update.update_hash


class RunPlanDiffers(CatalogInvariantError):
    """The run's plan names other dependencies than the registered ones (MetaTables #154).

    A runner that skipped reading its registered dependencies rebuilds them and retries.
    """

    code = "run_plan_differs"


def _require(condition, message, error=CatalogInvariantError):
    if not condition:
        raise error(message)


def _ordered_nodes(nodes, edges):
    remaining = {key: set() for key in nodes}
    for edge in edges:
        if edge["kind"] == "depends_on":
            remaining[edge["target"]].add(edge["source"])
    ordered = []
    while remaining:
        ready = sorted(key for key, parents in remaining.items() if not parents)
        _require(ready, "Run graph contains a cycle")
        ordered.extend(ready)
        for key in ready:
            del remaining[key]
        for parents in remaining.values():
            parents.difference_update(ready)
    return ordered


def build_snapshot(session, actor, root_uid, plan):
    declared = {node["update_uid"]: node for node in plan["nodes"]}
    _require(len(declared) == len(plan["nodes"]), "Duplicate updater in run plan")
    _require(str(root_uid) in declared, "Run plan must contain its root")
    _require(plan["update_tree"] or len(declared) == 1, "Dependencies disabled for this invocation")
    uids = [UUID(uid) for uid in declared]
    updates = {str(row.uid): row for row in session.scalars(select(UpdateNode).where(UpdateNode.uid.in_(uids)))}
    _require(len(updates) == len(declared), "Run plan contains unavailable updates")
    dependency_rows = list(session.scalars(select(UpdateDependency).where(UpdateDependency.update_uid.in_(uids))))
    input_rows = list(session.scalars(select(UpdateTableDependency).where(UpdateTableDependency.update_uid.in_(uids))))
    upstream = {uid: set() for uid in declared}
    inputs = {uid: set() for uid in declared}
    for row in dependency_rows:
        upstream[str(row.update_uid)].add(str(row.upstream_update_uid))
    for row in input_rows:
        inputs[str(row.update_uid)].add(str(row.upstream_table_uid))
    context_updates = {}
    if not plan["update_tree"]:
        context_updates = {str(row.uid): row for row in session.scalars(select(UpdateNode).where(
            UpdateNode.uid.in_([UUID(uid) for uid in upstream[str(root_uid)]])
        ))}
        _require(context_updates.keys() == upstream[str(root_uid)], "Run input producer is unavailable")
    for uid, node in declared.items():
        _require(set(node["upstream_update_uids"]) == upstream[uid] and
                 set(node["input_table_uids"]) == inputs[uid], "Run plan differs from registered dependencies",
                 RunPlanDiffers)
        _require(node["update_hash"] == updates[uid].update_hash, "Run plan updater hash differs")
        if plan["update_tree"]:
            _require(upstream[uid] <= declared.keys(), "Run plan omits an executable dependency")
    reached, frontier = set(), [str(root_uid)]
    while frontier:
        uid = frontier.pop()
        if uid not in reached:
            reached.add(uid)
            if plan["update_tree"]:
                frontier.extend(upstream[uid])
    _require(reached == declared.keys(), "Run plan contains unrelated updates")
    table_uids = {row.output_table_uid for row in [*updates.values(), *context_updates.values()]}
    table_uids.update(UUID(uid) for values in inputs.values() for uid in values)
    namespaces = names_by_table(session, table_uids)
    tables = {str(row.uid): (row, namespaces[row.uid])
              for row in session.scalars(select(MetaTable).where(MetaTable.uid.in_(table_uids)))}
    _require(len(tables) == len(table_uids), "Run plan contains unavailable tables")
    grants = GrantRepository(session)
    for uid in table_uids:
        _require(grants.may_access_table(table_uid=uid, actor=actor, action="tables.get_data"), "Run input is unavailable")
    nodes, edges = [], []
    for uid, (table, table_namespaces) in sorted(tables.items()):
        nodes.append({"id": f"table:{uid}", "uid": uid,
                      "kind": "time_index_table" if table.kind == "time_index" else "table",
                      "label": table.physical_table_name or table.identifier or uid, "namespaces": table_namespaces})
    for uid, update in sorted(updates.items()):
        _require(grants.may_access_table(table_uid=update.output_table_uid, actor=actor, action="tables.operate_updaters"),
                 "Run updater is unavailable")
        nodes.append({"id": f"update:{uid}", "uid": uid, "kind": "update", "label": updater_label(update),
                      "update_hash": update.update_hash, "output_table_uid": str(update.output_table_uid),
                      "namespaces": tables[str(update.output_table_uid)][1]})
        edges.append({"source": f"update:{uid}", "target": f"table:{update.output_table_uid}", "kind": "writes"})
        for parent in sorted(upstream[uid]):
            source = f"update:{parent}" if plan["update_tree"] else f"table:{context_updates[parent].output_table_uid}"
            edges.append({"source": source, "target": f"update:{uid}",
                          "kind": "depends_on" if plan["update_tree"] else "reads"})
        edges.extend({"source": f"table:{table_uid}", "target": f"update:{uid}", "kind": "reads"}
                     for table_uid in sorted(inputs[uid]))
    _require(len(nodes) <= MAX_NODES and len(edges) <= MAX_EDGES, "Run graph exceeds node or edge limit")
    _ordered_nodes([node["id"] for node in nodes if node["kind"] == "update"], edges)
    snapshot = {"version": 1, "root_id": f"update:{root_uid}", "nodes": nodes, "edges": edges,
                "options": {"update_tree": plan["update_tree"], "update_only_tree": plan["update_only_tree"]}}
    _require(len(json.dumps(snapshot).encode()) <= MAX_SNAPSHOT_BYTES, "Run graph exceeds snapshot size limit")
    return snapshot


def create_graph(session, run, snapshot):
    run.root_run_uid = run.uid
    states = {node["id"]: {"state": "pending", "run_uid": None, "started_at": None,
                           "ended_at": None, "reason": None}
              for node in snapshot["nodes"] if node["kind"] == "update"}
    states[snapshot["root_id"]]["run_uid"] = str(run.uid)
    session.add(UpdateRunGraph(root_run_uid=run.uid, snapshot=snapshot, node_states=states))


def admit_dependency(session, actor, root_uid, update_uid, trace_id):
    root = session.get(UpdateRun, root_uid)
    graph = session.get(UpdateRunGraph, root_uid)
    _require(root is not None and graph is not None and root.ended_at is None,
             "Root run is unavailable or already finished")
    _require(root.updated_by_user_uid == actor.user_uid and root.trace_id == trace_id,
             "Dependency must belong to the admitted invocation")
    state = graph.node_states.get(f"update:{update_uid}")
    _require(state is not None and state["state"] == "pending" and state["run_uid"] is None,
             "Dependency is not an unstarted node of this run")
    _require(root.update_uid != update_uid, "Root cannot be admitted as its own dependency")
    node = next(item for item in graph.snapshot["nodes"] if item["id"] == f"update:{update_uid}")
    update = session.get(UpdateNode, update_uid)
    _require(update is not None and update.update_hash == node["update_hash"], "Updater differs from admitted plan")
    by_id = {item["id"]: item for item in graph.snapshot["nodes"]}
    grants = GrantRepository(session)
    for edge in graph.snapshot["edges"]:
        if edge["target"] == node["id"]:
            parent = by_id[edge["source"]]
            table_uid = UUID(parent.get("output_table_uid") or parent["uid"])
            _require(grants.may_access_table(table_uid=table_uid, actor=actor, action="tables.get_data"),
                     "Run input is unavailable")
    _ready(graph, f"update:{update_uid}")
    return graph


def link_dependency(graph, run):
    run.root_run_uid = graph.root_run_uid
    states = deepcopy(graph.node_states)
    states[f"update:{run.update_uid}"]["run_uid"] = str(run.uid)
    graph.node_states = states


def _ready(graph, node_id):
    parents = [edge["source"] for edge in graph.snapshot["edges"]
               if edge["kind"] == "depends_on" and edge["target"] == node_id]
    _require(all(graph.node_states[parent]["state"] in SUCCESS for parent in parents),
             "Required dependencies have not completed successfully")


def node_progress(session, run, state, reason=None):
    graph = session.get(UpdateRunGraph, run.root_run_uid) if run.root_run_uid else None
    _require(graph is not None, "Historical graph unavailable")
    states = deepcopy(graph.node_states)
    node = states.get(f"update:{run.update_uid}")
    _require(node is not None and node["run_uid"] == str(run.uid), "Run membership differs")
    if node["state"] == state and node["reason"] == reason:
        return
    root = session.get(UpdateRun, graph.root_run_uid)
    _require(run.ended_at is None and root.ended_at is None, "Run has already finished")
    if reason == "dependencies_only":
        _require(run.uid == root.uid and graph.snapshot["options"]["update_only_tree"],
                 "Dependency-only skip was not admitted for this root")
    _require(node["state"] == "pending", "Node progress cannot overwrite an existing outcome")
    _ready(graph, f"update:{run.update_uid}")
    node.update(state=state, reason=reason)
    now = utc_now().isoformat()
    if state == "running":
        node["started_at"] = now
    else:
        node["ended_at"] = now
    graph.node_states = states


def finish_graph(session, run, error):
    if run.root_run_uid is None or run.ended_at is not None:
        return
    graph = session.get(UpdateRunGraph, run.root_run_uid)
    _require(graph is not None, "Historical graph unavailable")
    states = deepcopy(graph.node_states)
    key = f"update:{run.update_uid}"
    node = states[key]
    now = utc_now().isoformat()
    if not error:
        _require(node["state"] in {"running", "skipped"}, "Node calculation has not started")
        if run.uid == graph.root_run_uid:
            _require(all(value["state"] in SUCCESS for name, value in states.items() if name != key),
                     "Root cannot succeed before its dependencies")
    if run.uid == graph.root_run_uid:
        _require(not any(value["run_uid"] and name != key and value["state"] in {"pending", "running"}
                         for name, value in states.items()), "A dependency run is still unfinished")
        for name in _ordered_nodes(states, graph.snapshot["edges"]):
            current = states[name]
            if current["state"] != "pending":
                continue
            parents = [edge["source"] for edge in graph.snapshot["edges"]
                       if edge["kind"] == "depends_on" and edge["target"] == name]
            blocked = any(states[parent]["state"] in {"failed", "blocked"} for parent in parents)
            if blocked:
                current.update(state="blocked", ended_at=now, reason="dependency_failed")
            elif name != key:
                current.update(state="not_run", ended_at=now, reason="invocation_ended")
    if node["state"] != "blocked":
        if error:
            node.update(state="failed", ended_at=now,
                        reason="calculation_failed" if node["started_at"] else "preparation_failed")
        elif node["state"] != "skipped":
            node.update(state="succeeded", ended_at=now)
    graph.node_states = states


def run_summary(run):
    duration = None
    if run.ended_at:
        start = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=timezone.utc)
        end = run.ended_at if run.ended_at.tzinfo else run.ended_at.replace(tzinfo=timezone.utc)
        duration = (end - start).total_seconds()
    return {"root_run_uid": str(run.root_run_uid) if run.root_run_uid else None,
            "graph_availability": "available" if run.root_run_uid else "unavailable",
            "outcome": "unfinished" if run.ended_at is None else "failed" if run.error_on_update else "succeeded",
            "duration_seconds": duration,
            "job_run_uid": (run.log_capture or {}).get("job_run_uid")}


def read_graph(session, actor, selected):
    # One statement reads the result and node states from the same committed
    # version, including when a dependency link is opened during completion.
    pair = session.execute(select(UpdateRunGraph, UpdateRun).join(
        UpdateRun, UpdateRun.uid == UpdateRunGraph.root_run_uid
    ).where(UpdateRunGraph.root_run_uid == selected.root_run_uid)
        .execution_options(populate_existing=True)).one_or_none() if selected.root_run_uid else None
    if pair is None:
        return {"availability": "unavailable", "run_uid": str(selected.uid), "root_run_uid": None,
                "nodes": [], "edges": [], "root_id": "", "partial": False}
    graph, root = pair
    root_node = session.get(UpdateNode, root.update_uid)
    grants = GrantRepository(session)
    if root_node is None or not grants.may_access_table(table_uid=root_node.output_table_uid, actor=actor):
        return None
    # Attempt records bound each node's timeline: admission to completion around the
    # calculation window that node_states records.
    attempts = {str(row.uid): row for row in session.scalars(select(UpdateRun).where(UpdateRun.uid.in_(
        [UUID(state["run_uid"]) for state in graph.node_states.values() if state["run_uid"]])))}
    nodes = []
    for saved in graph.snapshot["nodes"]:
        table_uid = UUID(saved.get("output_table_uid") or saved["uid"])
        if not grants.may_access_table(table_uid=table_uid, actor=actor):
            continue
        if saved["kind"] == "update" and session.get(UpdateNode, UUID(saved["uid"])) is None:
            continue
        node = dict(saved)
        if node["kind"] == "update":
            node.update(graph.node_states[node["id"]])
            node["status"] = node["state"]
            attempt = attempts.get(node["run_uid"])
            node["attempt_started_at"] = attempt.started_at if attempt else None
            node["attempt_ended_at"] = attempt.ended_at if attempt else None
        nodes.append(node)
    ids = {node["id"] for node in nodes}
    return {"availability": "available", "run_uid": str(selected.uid), "root_run_uid": str(root.uid),
            "root_update_uid": str(root.update_uid), "root_id": graph.snapshot["root_id"],
            "version": graph.snapshot["version"], "options": graph.snapshot["options"],
            "selected_node_id": f"update:{selected.update_uid}", "nodes": nodes,
            "edges": [edge for edge in graph.snapshot["edges"] if edge["source"] in ids and edge["target"] in ids],
            "partial": len(nodes) != len(graph.snapshot["nodes"]),
            "started_at": root.started_at, "ended_at": root.ended_at, **run_summary(root)}
