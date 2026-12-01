"""The saved graph and node states of an invocation, and its lifecycle (ADR 0031)."""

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
    UpdateInvocation,
    UpdateInvocationHead,
    UpdateNode,
    UpdateRun,
    UpdateTableDependency,
    utc_now,
)
from metatables.api.backend.persistence.updates import UpdateRepository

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


def _register_edges(session, actor, updates, upstream, inputs):
    """Make each plan node's registered dependencies the ones the plan declares (MetaTables #162).

    The plan is what the updaters' code declares, so admitting it registers its edges:
    a run sends no request per edge. Only a node whose edges differ is rewritten. A new
    edge to another updater needs the right to operate that updater too, as connecting
    one by itself does, and the result must stay acyclic.
    """
    rows = {uid: (set(), set()) for uid in updates}
    keys = [UUID(uid) for uid in updates]
    for row in session.scalars(select(UpdateDependency).where(UpdateDependency.update_uid.in_(keys))):
        rows[str(row.update_uid)][0].add(str(row.upstream_update_uid))
    for row in session.scalars(select(UpdateTableDependency).where(UpdateTableDependency.update_uid.in_(keys))):
        rows[str(row.update_uid)][1].add(str(row.upstream_table_uid))
    changed = [uid for uid in sorted(updates) if rows[uid] != (upstream[uid], inputs[uid])]
    added = {UUID(parent) for uid in changed for parent in upstream[uid] - rows[uid][0]}
    if added:
        producers = list(session.scalars(select(UpdateNode).where(UpdateNode.uid.in_(added))))
        _require(len(producers) == len(added) and GrantRepository(session).may_access_tables(
            table_uids={producer.output_table_uid for producer in producers}, actor=actor,
            action="tables.operate_updaters"), "Run input producer is unavailable")
    repository = UpdateRepository(session)
    # Every changed node loses its old edges before any new one is added, so an edge
    # being removed never makes a new one look like a cycle.
    for uid in changed:
        repository.clear_dependencies(update_uid=UUID(uid))
    for uid in changed:
        for parent in sorted(upstream[uid]):
            repository.add_upstream_update(update_uid=UUID(uid), upstream_uid=UUID(parent))
        for table_uid in sorted(inputs[uid]):
            repository.add_upstream_table(update_uid=UUID(uid), table_uid=UUID(table_uid))
    for update in updates.values():
        update.ogm_dependencies_linked = True
    session.flush()


def build_snapshot(session, actor, plan):
    """Register a run plan's dependencies and return the graph to save.

    The plan is the union of the graphs of the updaters the caller passed. Its heads are
    the nodes no other node of the plan depends on.
    """
    declared = {node["update_uid"]: node for node in plan["nodes"]}
    _require(len(declared) == len(plan["nodes"]), "Duplicate updater in run plan")
    uids = [UUID(uid) for uid in declared]
    updates = {str(row.uid): row for row in session.scalars(select(UpdateNode).where(UpdateNode.uid.in_(uids)))}
    _require(len(updates) == len(declared), "Run plan contains unavailable updates")
    grants = GrantRepository(session)
    upstream = {uid: set(node["upstream_update_uids"]) for uid, node in declared.items()}
    inputs = {uid: set(node["input_table_uids"]) for uid, node in declared.items()}
    # One query per right for the whole plan, not one per table (MetaTables #167).
    _require(grants.may_access_tables(table_uids={update.output_table_uid for update in updates.values()},
                                      actor=actor, action="tables.operate_updaters"), "Run updater is unavailable")
    for uid, node in declared.items():
        _require(node["update_hash"] == updates[uid].update_hash, "Run plan updater hash differs")
        if plan["update_tree"]:
            _require(upstream[uid] <= declared.keys(), "Run plan omits an executable dependency")
    _register_edges(session, actor, updates, upstream, inputs)
    # With dependencies disabled only the updaters passed run. A producer that was not
    # passed is shown as the table it writes, not as a node.
    outside = {parent for parents in upstream.values() for parent in parents} - declared.keys()
    context_updates = {str(row.uid): row for row in session.scalars(select(UpdateNode).where(
        UpdateNode.uid.in_([UUID(uid) for uid in outside])))} if outside else {}
    _require(context_updates.keys() == outside, "Run input producer is unavailable")
    table_uids = {row.output_table_uid for row in [*updates.values(), *context_updates.values()]}
    table_uids.update(UUID(uid) for values in inputs.values() for uid in values)
    namespaces = names_by_table(session, table_uids)
    tables = {str(row.uid): (row, namespaces[row.uid])
              for row in session.scalars(select(MetaTable).where(MetaTable.uid.in_(table_uids)))}
    _require(len(tables) == len(table_uids), "Run plan contains unavailable tables")
    _require(grants.may_access_tables(table_uids=table_uids, actor=actor, action="tables.get_data"),
             "Run input is unavailable")
    nodes, edges = [], []
    for uid, (table, table_namespaces) in sorted(tables.items()):
        nodes.append({"id": f"table:{uid}", "uid": uid,
                      "kind": "time_index_table" if table.kind == "time_index" else "table",
                      "label": table.physical_table_name or table.identifier or uid, "namespaces": table_namespaces})
    for uid, update in sorted(updates.items()):
        nodes.append({"id": f"update:{uid}", "uid": uid, "kind": "update", "label": updater_label(update),
                      "update_hash": update.update_hash, "output_table_uid": str(update.output_table_uid),
                      "namespaces": tables[str(update.output_table_uid)][1]})
        edges.append({"source": f"update:{uid}", "target": f"table:{update.output_table_uid}", "kind": "writes"})
        for parent in sorted(upstream[uid]):
            if parent in declared:
                edges.append({"source": f"update:{parent}", "target": f"update:{uid}", "kind": "depends_on"})
            else:
                edges.append({"source": f"table:{context_updates[parent].output_table_uid}",
                              "target": f"update:{uid}", "kind": "reads"})
        edges.extend({"source": f"table:{table_uid}", "target": f"update:{uid}", "kind": "reads"}
                     for table_uid in sorted(inputs[uid]))
    _require(len(nodes) <= MAX_NODES and len(edges) <= MAX_EDGES, "Run graph exceeds node or edge limit")
    _ordered_nodes([node["id"] for node in nodes if node["kind"] == "update"], edges)
    depended_on = {edge["source"] for edge in edges if edge["kind"] == "depends_on"}
    snapshot = {"version": 2, "head_ids": sorted(f"update:{uid}" for uid in declared if f"update:{uid}" not in depended_on),
                "nodes": nodes, "edges": edges,
                "options": {"update_tree": plan["update_tree"], "update_only_tree": plan["update_only_tree"]}}
    _require(len(json.dumps(snapshot).encode()) <= MAX_SNAPSHOT_BYTES, "Run graph exceeds snapshot size limit")
    return snapshot


def create_invocation(session, actor, snapshot, *, execution_uid, trace_id, job_run_uid, uid=None,
                      node_runner_user_uid=None):
    """Open an invocation for an admitted plan, with every node pending.

    ``uid`` and ``node_runner_user_uid`` come from a run whose nodes execute in Job runs
    (ADR 0032): its caller chooses the uid before any node starts, and names the one
    other user that may start the nodes. ``trace_id`` is the platform trace of the
    opening request (ADR 0034).
    """
    states = {node["id"]: {"state": "pending", "run_uid": None, "started_at": None,
                           "ended_at": None, "reason": None}
              for node in snapshot["nodes"] if node["kind"] == "update"}
    invocation = UpdateInvocation(execution_uid=execution_uid, trace_id=trace_id,
                                  started_by_user_uid=actor.user_uid, job_run_uid=job_run_uid,
                                  node_runner_user_uid=node_runner_user_uid,
                                  snapshot=snapshot, node_states=states, **({"uid": uid} if uid else {}))
    session.add(invocation)
    session.flush()
    session.add_all(UpdateInvocationHead(invocation_uid=invocation.uid, update_uid=UUID(head.split(":", 1)[1]))
                    for head in snapshot["head_ids"])
    return invocation


def admit_node(session, actor, invocation, update_uid, execution_uid):
    """Check that ``update_uid`` may start now as a node of this open invocation."""
    _require(invocation is not None and invocation.ended_at is None,
             "Invocation is unavailable or already finished")
    # Its starter, or the user the starter named to run its nodes (ADR 0032).
    runners = {invocation.started_by_user_uid, invocation.node_runner_user_uid} - {None}
    _require(actor.user_uid in runners and invocation.execution_uid == execution_uid,
             "Node must belong to the admitted invocation")
    state = invocation.node_states.get(f"update:{update_uid}")
    _require(state is not None and state["state"] == "pending" and state["run_uid"] is None,
             "Update is not an unstarted node of this invocation")
    node = next(item for item in invocation.snapshot["nodes"] if item["id"] == f"update:{update_uid}")
    update = session.get(UpdateNode, update_uid)
    _require(update is not None and update.update_hash == node["update_hash"], "Updater differs from admitted plan")
    by_id = {item["id"]: item for item in invocation.snapshot["nodes"]}
    parents = [by_id[edge["source"]] for edge in invocation.snapshot["edges"] if edge["target"] == node["id"]]
    _require(GrantRepository(session).may_access_tables(
        table_uids={parent.get("output_table_uid") or parent["uid"] for parent in parents},
        actor=actor, action="tables.get_data"), "Run input is unavailable")
    _ready(invocation, f"update:{update_uid}")


def link_run(invocation, run):
    """Attach a started execution to its node. A node starts only when its dependencies
    are done, so its calculation starts with it."""
    run.invocation_uid = invocation.uid
    states = deepcopy(invocation.node_states)
    states[f"update:{run.update_uid}"].update(
        state="running", run_uid=str(run.uid), started_at=utc_now().isoformat())
    invocation.node_states = states


def _parents(snapshot, node_id):
    return [edge["source"] for edge in snapshot["edges"]
            if edge["kind"] == "depends_on" and edge["target"] == node_id]


def _ready(invocation, node_id):
    _require(all(invocation.node_states[parent]["state"] in SUCCESS
                 for parent in _parents(invocation.snapshot, node_id)),
             "Required dependencies have not completed successfully")


def _settle(invocation, states, now):
    """Close the invocation: give every node that never started its final state."""
    _require(not any(value["state"] == "running" for value in states.values()), "A node run is still unfinished")
    snapshot = invocation.snapshot
    dependencies_only = snapshot["options"]["update_only_tree"]
    for name in _ordered_nodes(states, snapshot["edges"]):
        current = states[name]
        if current["state"] != "pending":
            continue
        parents = [states[parent]["state"] for parent in _parents(snapshot, name)]
        if any(state in {"failed", "blocked"} for state in parents):
            current.update(state="blocked", ended_at=now, reason="dependency_failed")
        elif dependencies_only and name in snapshot["head_ids"] and all(state in SUCCESS for state in parents):
            current.update(state="skipped", ended_at=now, reason="dependencies_only")
        else:
            current.update(state="not_run", ended_at=now, reason="invocation_ended")
    invocation.ended_at = utc_now()
    invocation.failed = any(states[head]["state"] not in SUCCESS for head in snapshot["head_ids"])


def finish_node(session, run, error, close=False, reason=None):
    """Record the end of a node's execution; ``close`` also ends its invocation.

    ``reason`` is ``process_stopped`` when another process ends the run because its own
    stopped without reporting (ADR 0036). That also ends the invocation when the process
    that stopped is the one that ran it: nothing is left to run its other nodes.
    """
    if run.invocation_uid is None or run.ended_at is not None:
        return
    invocation = session.get(UpdateInvocation, run.invocation_uid)
    _require(invocation is not None, "Historical graph unavailable")
    states = deepcopy(invocation.node_states)
    key = f"update:{run.update_uid}"
    node = states.get(key)
    _require(node is not None and node["run_uid"] == str(run.uid), "Run membership differs")
    now = utc_now().isoformat()
    node.update(state="failed" if error else "succeeded", ended_at=now,
                reason=(reason or "calculation_failed") if error else None)
    if reason == "process_stopped":
        stopped = (run.log_capture or {}).get("job_run_uid")
        ran_the_invocation = stopped is not None and str(invocation.job_run_uid) == str(stopped)
        close = ran_the_invocation and not any(value["state"] == "running" for value in states.values())
    if error:
        # Everything downstream of a failed node is blocked at once, not at the close.
        for name in _ordered_nodes(states, invocation.snapshot["edges"]):
            if states[name]["state"] == "pending" and any(
                    states[parent]["state"] in {"failed", "blocked"}
                    for parent in _parents(invocation.snapshot, name)):
                states[name].update(state="blocked", ended_at=now, reason="dependency_failed")
    if close and invocation.ended_at is None:
        _settle(invocation, states, now)
    invocation.node_states = states


def close_invocation(session, invocation):
    """End an invocation whose runner stopped with nodes left."""
    if invocation.ended_at is not None:
        return
    states = deepcopy(invocation.node_states)
    _settle(invocation, states, utc_now().isoformat())
    invocation.node_states = states


def invocation_summary(invocation):
    duration = None
    if invocation.ended_at:
        duration = (_aware(invocation.ended_at) - _aware(invocation.started_at)).total_seconds()
    return {"invocation_uid": str(invocation.uid), "started_at": invocation.started_at,
            "ended_at": invocation.ended_at, "duration_seconds": duration,
            "outcome": "unfinished" if invocation.ended_at is None else "failed" if invocation.failed else "succeeded",
            "job_run_uid": str(invocation.job_run_uid) if invocation.job_run_uid else None,
            "trace_id": invocation.trace_id}


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def run_summary(run):
    duration = None
    if run.ended_at:
        duration = (_aware(run.ended_at) - _aware(run.started_at)).total_seconds()
    return {"invocation_uid": str(run.invocation_uid) if run.invocation_uid else None,
            "graph_availability": "available" if run.invocation_uid else "unavailable",
            "outcome": "unfinished" if run.ended_at is None else "failed" if run.error_on_update else "succeeded",
            "duration_seconds": duration,
            "job_run_uid": (run.log_capture or {}).get("job_run_uid")}


def head_predicate(actor):
    """SQL over ``UpdateInvocation``: the actor can read the table of at least one head."""
    return select(UpdateInvocationHead.invocation_uid).join(
        UpdateNode, UpdateNode.uid == UpdateInvocationHead.update_uid).join(
        MetaTable, MetaTable.uid == UpdateNode.output_table_uid).where(
        UpdateInvocationHead.invocation_uid == UpdateInvocation.uid,
        GrantRepository.table_access_predicate(actor)).exists()


def read_graph(session, actor, invocation_uid, selected=None):
    """The whole saved graph of an invocation with its node states.

    ``selected`` is the run the reader opened, if any; the graph is the same whichever
    run of the invocation that is. ``None`` means the reader may not see the invocation.
    """
    # One statement reads the invocation and its node states from the same committed
    # version, including when a node is linked during a completion.
    invocation = session.execute(select(UpdateInvocation).where(UpdateInvocation.uid == invocation_uid)
        .execution_options(populate_existing=True)).scalar_one_or_none() if invocation_uid else None
    if invocation is None:
        return {"availability": "unavailable", "run_uid": str(selected.uid) if selected else None,
                "invocation_uid": None, "nodes": [], "edges": [], "head_ids": [], "partial": False}
    if session.scalar(select(UpdateInvocation.uid).where(
            UpdateInvocation.uid == invocation.uid, head_predicate(actor))) is None:
        return None
    grants = GrantRepository(session)
    # Attempt records bound each node's timeline: admission to completion around the
    # calculation window that node_states records.
    attempts = {str(row.uid): row for row in session.scalars(select(UpdateRun).where(UpdateRun.uid.in_(
        [UUID(state["run_uid"]) for state in invocation.node_states.values() if state["run_uid"]])))}
    nodes = []
    for saved in invocation.snapshot["nodes"]:
        table_uid = UUID(saved.get("output_table_uid") or saved["uid"])
        if not grants.may_access_table(table_uid=table_uid, actor=actor):
            continue
        if saved["kind"] == "update" and session.get(UpdateNode, UUID(saved["uid"])) is None:
            continue
        node = dict(saved)
        if node["kind"] == "update":
            node.update(invocation.node_states[node["id"]])
            node["status"] = node["state"]
            attempt = attempts.get(node["run_uid"])
            node["attempt_started_at"] = attempt.started_at if attempt else None
            node["attempt_ended_at"] = attempt.ended_at if attempt else None
        nodes.append(node)
    ids = {node["id"] for node in nodes}
    head_ids = invocation.snapshot["head_ids"]
    return {"availability": "available", "run_uid": str(selected.uid) if selected else None,
            "head_ids": [head for head in head_ids if head in ids],
            "head_update_uids": [head.split(":", 1)[1] for head in head_ids if head in ids],
            "version": invocation.snapshot["version"], "options": invocation.snapshot["options"],
            "selected_node_id": f"update:{selected.update_uid}" if selected else None, "nodes": nodes,
            "edges": [edge for edge in invocation.snapshot["edges"] if edge["source"] in ids and edge["target"] in ids],
            "partial": len(nodes) != len(invocation.snapshot["nodes"]),
            "graph_availability": "available", **invocation_summary(invocation)}
