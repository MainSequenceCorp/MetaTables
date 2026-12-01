"""Actual migrated catalogs, HTTP admission and invocation graphs (ADR 0006, ADR 0031)."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.routes.update_crud import router as crud
from metatables.api.app.routes.update_runs import execution_router, router
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    UpdateDependency,
    UpdateDetails,
    UpdateInvocation,
    UpdateNode,
    UpdateRun,
    UpdateTableDependency,
)
from metatables.api.backend.persistence.updates import UpdateRepository
from tests.catalog.test_migration import catalog, empty_catalog  # noqa: F401


@pytest.fixture
def graph_app(catalog, monkeypatch):
    actor = TrustedActorFacts(uuid4(), True, frozenset())
    updates, tables = {}, {}
    with Session(catalog) as session:
        repository = UpdateRepository(session)
        for name in ("root", "first", "second", "shared", "input"):
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=uuid4(), physical_table_name=name,
                management_mode="external_registered", schema_management_mode="external_registered",
                provisioning_status="active", time_index=TimeIndexSpec(
                    time_index_name="time", index_names=("time",), columns_by_name={"time": "timestamptz"})))
            tables[name] = table.uid
            GrantRepository(session).set_table_grant(table_uid=table.uid, principal_kind="user",
                principal_uid=actor.user_uid,
                role="owner")
            if name != "input":
                updates[name] = repository.register_update(output_table_uid=table.uid, update_hash=name,
                    build_configuration={"configuration_schema_version": 2,
                        "table_updater_class_import_path": {"module": "sample", "qualname": name}}).uid
        for child, parent in (("root", "first"), ("root", "second"), ("first", "shared"), ("second", "shared")):
            repository.add_upstream_update(update_uid=updates[child], upstream_uid=updates[parent])
        repository.add_upstream_table(update_uid=updates["root"], table_uid=tables["input"])
        session.commit()

    monkeypatch.setattr("metatables.api.backend.integrations.run_logs.capture_for_run",
                        lambda state, job: {"mode": "unavailable", "job_run_uid": str(job) if job else None})

    def make():
        app = FastAPI()
        app.state.runtime = object()
        app.include_router(router)
        app.include_router(execution_router)
        app.include_router(crud)
        app.dependency_overrides[trusted_actor_facts] = lambda: actor

        @app.middleware("http")
        async def request_trace(request, call_next):
            """Stands in for the SDK's request identity: the request's trace is current."""
            token = context.attach(TraceContextTextMapPropagator().extract(dict(request.headers)))
            try:
                return await call_next(request)
            finally:
                context.detach(token)

        def sessions():
            with Session(catalog) as session:
                yield session
        app.dependency_overrides[catalog_session] = sessions
        return TestClient(app)

    plan = {"update_tree": True, "update_only_tree": False, "nodes": [
        {"update_uid": str(updates[name]), "update_hash": name,
         "upstream_update_uids": [str(updates[parent]) for parent in parents],
         "input_table_uids": [str(tables["input"])] if name == "root" else []}
        for name, parents in (("root", ["first", "second"]), ("first", ["shared"]), ("second", ["shared"]), ("shared", []))]}
    with make() as http:
        yield SimpleNamespace(http=http, make=make, engine=catalog, actor=actor, updates=updates, tables=tables, plan=plan)


def start(f, name, invocation=None, plan=None, **extra):
    """Start a node: the first start of an invocation carries the plan, later ones name it."""
    payload = {"admission_uid": str(uuid4()), "execution_uid": invocation["execution_uid"] if invocation else str(uuid4()), **extra}
    payload.update({"invocation_uid": invocation["invocation_uid"]} if invocation
                   else {"graph_plan": plan if plan is not None else f.plan})
    response = f.http.patch(f"/time-index-table-updates/{f.updates[name]}/set-start-of-execution/", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["table_update_run"], payload


def traced(trace_id):
    """The headers of a request in the platform trace ``trace_id``."""
    return {"traceparent": f"00-{trace_id}-{uuid4().hex[:16]}-01"}


def finish(f, name, run, error=False, close=False):
    response = f.http.patch(f"/time-index-table-updates/{f.updates[name]}/set-end-of-execution/",
        json={"table_update_run_uid": run["uid"], "error_on_update": error, "close_invocation": close})
    assert response.status_code == 200, response.text


def graph(f, run):
    response = f.http.get(f"/table-update-runs/{run['uid']}/graph/")
    assert response.status_code == 200, response.text
    return response.json()


def states(saved):
    return {node["label"]: node["state"] for node in saved["nodes"] if node["kind"] == "update"}


def plan_of(f, *names, **options):
    """The plan of the named nodes, with the edges the fixture registered."""
    return {"update_tree": True, "update_only_tree": False, **options,
            "nodes": [node for node in f.plan["nodes"] if node["update_uid"] in {str(f.updates[name]) for name in names}]}


def test_history_preserves_topology_and_each_invocations_states(graph_app):
    f = graph_app
    shared, admission = start(f, "shared", job_run_uid=str(uuid4()))
    retry = f.http.patch(f"/time-index-table-updates/{f.updates['shared']}/set-start-of-execution/", json=admission)
    assert retry.status_code == 201 and retry.json()["table_update_run"]["uid"] == shared["uid"]
    assert shared["invocation_uid"] and shared["invocation_uid"] != shared["uid"]
    # A start records its node as running: nothing else reports the calculation's start.
    assert states(graph(f, shared)) == {"root": "pending", "first": "pending", "second": "pending", "shared": "running"}
    finish(f, "shared", shared)
    first, _ = start(f, "first", shared)
    # The failed end blocks everything downstream at once; the end of the last node closes.
    finish(f, "first", first, error=True, close=True)
    original = graph(f, shared)
    nodes = {node["label"]: node for node in original["nodes"] if node["kind"] == "update"}
    assert states(original) == {"root": "blocked", "first": "failed", "second": "not_run", "shared": "succeeded"}
    # The head never started: it has no execution, and its node has no calculation window.
    assert nodes["root"]["run_uid"] is None and nodes["root"]["started_at"] is None
    assert nodes["second"]["run_uid"] is None
    for name, run in (("shared", shared), ("first", first)):
        record = f.http.get(f"/table-update-runs/{run['uid']}/").json()
        assert nodes[name]["attempt_started_at"] == record["update_time_start"]
        assert nodes[name]["attempt_ended_at"] == record["update_time_end"] is not None
    assert original["outcome"] == "failed" and original["job_run_uid"] == admission["job_run_uid"]
    assert original["head_ids"] == [f"update:{f.updates['root']}"]
    assert original["head_update_uids"] == [str(f.updates["root"])]
    # Whichever run is opened, the graph is the same and only the selected node differs.
    other = graph(f, first)
    assert other["invocation_uid"] == shared["invocation_uid"]
    assert other["selected_node_id"] == f"update:{f.updates['first']}"
    assert {**other, "run_uid": None, "selected_node_id": None} == {**original, "run_uid": None, "selected_node_id": None}
    by_uid = f.http.get(f"/update-invocations/{shared['invocation_uid']}/graph/").json()
    assert by_uid["run_uid"] is None and by_uid["selected_node_id"] is None and by_uid["nodes"] == original["nodes"]
    with Session(f.engine) as session:
        UpdateRepository(session).clear_dependencies(update_uid=f.updates["root"])
        session.commit()
    alone = {"update_tree": True, "nodes": [{"update_uid": str(f.updates["root"]), "update_hash": "root"}]}
    newer, _ = start(f, "root", plan=alone)
    finish(f, "root", newer, close=True)
    # Replaying an old completion must not alter either invocation.
    finish(f, "first", first, error=True, close=True)
    assert graph(f, shared) == original
    assert states(graph(f, newer)) == {"root": "succeeded"} and graph(f, newer)["outcome"] == "succeeded"
    with f.make() as restarted:
        assert restarted.get(f"/table-update-runs/{shared['uid']}/graph/").json() == original
    failed = f.http.get("/update-invocations/", params={"outcome": "failed", "limit": 1}).json()
    assert failed["count"] == 1 and failed["results"][0]["uid"] == shared["invocation_uid"]
    assert failed["results"][0]["heads"] == [
        {"update_uid": str(f.updates["root"]), "label": "root", "update_hash": "root", "state": "blocked", "run_uid": None}]
    everything = f.http.get("/update-invocations/").json()
    assert everything["count"] == 2 and everything["results"][0]["uid"] == newer["invocation_uid"]
    assert everything["results"][0]["heads"][0]["run_uid"] == newer["uid"]
    headed = f.http.get("/update-invocations/", params={"head_update_uid": str(f.updates["root"])}).json()
    assert headed["count"] == 2
    assert f.http.get("/update-invocations/", params={"head_update_uid": str(f.updates["shared"])}).json()["count"] == 0
    # Table history lists executions, each naming its invocation.
    table_history = f.http.get("/table-update-runs/", params={
        "output_table_uid": str(f.tables["first"]), "limit": 1}).json()
    assert table_history["count"] == 1
    assert table_history["results"][0]["uid"] == first["uid"]
    assert table_history["results"][0]["invocation_uid"] == shared["invocation_uid"]
    # A run says whether its node is a head of its invocation.
    assert table_history["results"][0]["invocation_head"] is False
    assert f.http.get(f"/table-update-runs/{newer['uid']}/").json()["invocation_head"] is True
    assert f.http.get("/table-update-runs/", params={"output_table_uid": str(f.tables["root"])}).json()["count"] == 1
    assert f.http.get("/table-update-runs/", params={"output_table_uid": str(uuid4())}).json()["count"] == 0
    assert f.http.get("/table-update-runs/", params={"output_table_uid": "invalid"}).status_code == 422
    for path in ("/table-update-runs/", "/update-invocations/"):
        for query in ({"outcome": "invented"}, {"start_time": "2026-09-29"}, {"root_only": True},
                      {"start_time": "2026-09-29T00:00:00Z", "end_time": "2026-09-28T00:00:00Z"}):
            assert f.http.get(path, params=query).status_code == 422, (path, query)


def test_several_heads_are_one_invocation_and_a_failure_stops_only_what_needs_it(graph_app):
    f = graph_app
    # first and second share one dependency; neither depends on the other, so both are heads.
    plan = plan_of(f, "first", "second", "shared")
    shared, _ = start(f, "shared", plan=plan)
    finish(f, "shared", shared)
    first, _ = start(f, "first", shared)
    finish(f, "first", first, error=True)
    second, _ = start(f, "second", shared)
    finish(f, "second", second, close=True)
    saved = graph(f, shared)
    assert states(saved) == {"first": "failed", "second": "succeeded", "shared": "succeeded"}
    assert saved["head_ids"] == sorted(f"update:{f.updates[name]}" for name in ("first", "second"))
    # One head failed, so the invocation failed, and the other head still ran.
    assert saved["outcome"] == "failed"
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 3
        assert session.scalar(select(func.count()).select_from(UpdateInvocation)) == 1
    # The same whole graph is returned from every run of the invocation.
    for name, run in (("first", first), ("second", second), ("shared", shared)):
        opened = graph(f, run)
        assert opened["selected_node_id"] == f"update:{f.updates[name]}"
        assert opened["nodes"] == saved["nodes"] and opened["edges"] == saved["edges"]
    listed = f.http.get("/update-invocations/").json()["results"]
    assert len(listed) == 1 and listed[0]["head_count"] == 2 and listed[0]["node_count"] == 3
    assert {head["label"]: head["state"] for head in listed[0]["heads"]} == {"first": "failed", "second": "succeeded"}
    for name in ("first", "second"):
        assert f.http.get("/update-invocations/", params={"head_update_uid": str(f.updates[name])}).json()["count"] == 1
    # A caller who reads one head sees the invocation, marked partial, without the other head.
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=f.tables["first"], principal_kind="user", principal_uid=f.actor.user_uid)
        session.commit()
    limited = f.http.get(f"/update-invocations/{shared['invocation_uid']}/graph/").json()
    assert limited["partial"] and limited["head_update_uids"] == [str(f.updates["second"])]
    assert [head["label"] for head in f.http.get("/update-invocations/").json()["results"][0]["heads"]] == ["second"]


def test_an_updater_passed_with_its_consumer_is_one_inner_node(graph_app):
    f = graph_app
    # The plan of [first, shared]: shared is first's dependency, so only first is a head.
    saved_plan = plan_of(f, "first", "shared")
    shared, _ = start(f, "shared", plan=saved_plan)
    assert graph(f, shared)["head_update_uids"] == [str(f.updates["first"])]
    assert len(saved_plan["nodes"]) == 2


def _registered(f, name):
    with Session(f.engine) as session:
        upstream = set(session.scalars(select(UpdateDependency.upstream_update_uid).where(
            UpdateDependency.update_uid == f.updates[name])))
        inputs = set(session.scalars(select(UpdateTableDependency.upstream_table_uid).where(
            UpdateTableDependency.update_uid == f.updates[name])))
        return upstream, inputs, session.get(UpdateNode, f.updates[name]).ogm_dependencies_linked


def test_admitting_a_plan_registers_its_edges(graph_app):
    # The plan is what the code declares: admitting it makes the registered edges match,
    # so a run sends no request per edge (MetaTables #162).
    f = graph_app
    plan = deepcopy(f.plan)
    root = next(node for node in plan["nodes"] if node["update_uid"] == str(f.updates["root"]))
    root.update(upstream_update_uids=[str(f.updates["first"])], input_table_uids=[])
    plan["nodes"] = [node for node in plan["nodes"] if node["update_uid"] != str(f.updates["second"])]
    shared, _ = start(f, "shared", plan=plan)
    assert _registered(f, "root") == ({f.updates["first"]}, set(), True)
    assert _registered(f, "first") == ({f.updates["shared"]}, set(), True)
    finish(f, "shared", shared, close=True)
    # A plan that would close a cycle is refused and changes nothing.
    cyclic = deepcopy(plan)
    node = next(node for node in cyclic["nodes"] if node["update_uid"] == str(f.updates["shared"]))
    node["upstream_update_uids"] = [str(f.updates["root"])]
    response = f.http.patch(f"/time-index-table-updates/{f.updates['root']}/set-start-of-execution/",
                            json={"admission_uid": str(uuid4()), "graph_plan": cyclic})
    assert response.status_code == 409, response.text
    assert _registered(f, "shared") == (set(), set(), True)
    assert _registered(f, "root") == ({f.updates["first"]}, set(), True)


def test_get_or_create_finds_an_update_without_the_catalog_lock(graph_app, monkeypatch):
    # Every run asks for its updates; finding one never waits for the catalog (MetaTables #162).
    from metatables.api.backend.persistence import updates as persistence

    f = graph_app
    monkeypatch.setattr(persistence, "lock_catalog", lambda session: pytest.fail("locked to find an update"))
    with Session(f.engine) as session:
        update, created = UpdateRepository(session).get_or_create_update(
            output_table_uid=f.tables["first"], update_hash="first", build_configuration={},
            code_repository_branch_uid=None)
    assert update.uid == f.updates["first"] and not created


def test_invalid_admissions_roll_back_and_do_not_borrow_previous_states(graph_app):
    f = graph_app
    path = "/time-index-table-updates/{}/set-start-of-execution/"
    bad = deepcopy(f.plan)
    bad["nodes"] = bad["nodes"][:-1]
    response = f.http.patch(path.format(f.updates["root"]), json={"admission_uid": str(uuid4()), "graph_plan": bad})
    assert response.status_code == 409
    # A node cannot open an invocation before its dependencies, nor one it is not a node of.
    assert f.http.patch(path.format(f.updates["root"]),
        json={"admission_uid": str(uuid4()), "graph_plan": f.plan}).status_code == 409
    assert f.http.patch(path.format(f.updates["root"]),
        json={"admission_uid": str(uuid4()), "graph_plan": plan_of(f, "shared")}).status_code == 409
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 0
        assert session.scalar(select(func.count()).select_from(UpdateInvocation)) == 0
    shared, request = start(f, "shared")
    assert f.http.patch(path.format(f.updates["shared"]), json={**request, "execution_uid": "different"}).status_code == 409
    # Its dependency is still running, another execution uuid, and a second plan are all refused.
    assert f.http.patch(path.format(f.updates["first"]), json={"admission_uid": str(uuid4()),
        "invocation_uid": shared["invocation_uid"], "execution_uid": shared["execution_uid"]}).status_code == 409
    assert f.http.patch(path.format(f.updates["first"]), json={"admission_uid": str(uuid4()),
        "invocation_uid": shared["invocation_uid"], "execution_uid": shared["execution_uid"], "graph_plan": f.plan}).status_code == 422
    finish(f, "shared", shared)
    assert f.http.patch(path.format(f.updates["first"]), json={"admission_uid": str(uuid4()),
        "invocation_uid": shared["invocation_uid"], "execution_uid": "another"}).status_code == 409
    # A node that already ran is not admitted again.
    assert f.http.patch(path.format(f.updates["shared"]), json={"admission_uid": str(uuid4()),
        "invocation_uid": shared["invocation_uid"], "execution_uid": shared["execution_uid"]}).status_code == 409
    first, request = start(f, "first", shared)
    assert f.http.patch(path.format(f.updates["first"]), json=request).status_code == 201
    # Loss of the producer does not fabricate completion on restart.
    with f.make() as restarted:
        result = restarted.get(f"/table-update-runs/{shared['uid']}/graph/").json()
        assert result["outcome"] == "unfinished"
        assert states(result) == {"root": "pending", "first": "running", "second": "pending", "shared": "succeeded"}
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 2


def test_disabled_dependencies_run_only_what_was_passed_and_live_visibility(graph_app):
    f = graph_app
    plan = {**f.plan, "update_tree": False, "nodes": [f.plan["nodes"][0]]}
    root, _ = start(f, "root", plan=plan)
    finish(f, "root", root, close=True)
    current = graph(f, root)
    assert states(current) == {"root": "succeeded"}
    # The producers that were not passed are shown as the tables they write.
    kinds = {(edge["source"], edge["kind"]) for edge in current["edges"] if edge["target"] == f"update:{f.updates['root']}"}
    assert kinds == {(f"table:{f.tables[name]}", "reads") for name in ("first", "second", "input")}
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=f.tables["first"], principal_kind="user", principal_uid=f.actor.user_uid)
        session.commit()
    limited = graph(f, root)
    assert limited["partial"]
    assert str(f.tables["first"]) not in str(limited)
    assert limited["outcome"] == "succeeded"
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=f.tables["root"], principal_kind="user", principal_uid=f.actor.user_uid)
        session.commit()
    assert f.http.get(f"/table-update-runs/{root['uid']}/graph/").status_code == 404
    assert f.http.get(f"/update-invocations/{root['invocation_uid']}/graph/").status_code == 404
    assert f.http.get("/update-invocations/").json()["count"] == 0


def test_legacy_history_has_no_invented_graph(graph_app):
    f = graph_app
    response = f.http.post("/table-update-runs/", json={"time_index_table_update_uid": str(f.updates["root"])})
    assert response.status_code == 201, response.text
    run = response.json()
    assert graph(f, run)["availability"] == "unavailable"
    assert f.http.get("/table-update-runs/", params={"table_update_uid": str(f.updates["root"])}).json()["count"] == 1
    history = f.http.get("/table-update-runs/").json()
    assert history["count"] == 1
    assert history["results"][0]["uid"] == run["uid"]
    assert history["results"][0]["invocation_uid"] is None and history["results"][0]["invocation_head"] is False
    assert history["results"][0]["graph_availability"] == "unavailable"
    # Graphless history names the updater class like graphs do, not its hash.
    assert history["results"][0]["updater_label"] == "root"
    assert f.http.get(f"/table-update-runs/{run['uid']}/").json()["updater_label"] == "root"
    assert f.http.get("/update-invocations/").json()["count"] == 0
    shared, _ = start(f, "shared")
    finish(f, "shared", shared)
    dependency, _ = start(f, "first", shared)
    assert f.http.get("/update-invocations/").json()["count"] == 1
    all_runs = f.http.get("/table-update-runs/").json()
    assert all_runs["count"] == 3
    assert {r["uid"] for r in all_runs["results"]} == {shared["uid"], dependency["uid"], run["uid"]}
    older = f.http.get("/table-update-runs/", params={"limit": 1, "offset": 2}).json()
    assert older["count"] == 3 and older["results"][0]["uid"] == run["uid"]
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=f.tables["root"],
            principal_kind="user", principal_uid=f.actor.user_uid)
        session.commit()
    # Without its only head the invocation is not listed; the executions the caller reads still are.
    assert f.http.get("/update-invocations/").json()["count"] == 0
    remaining = f.http.get("/table-update-runs/").json()
    assert {r["uid"] for r in remaining["results"]} == {shared["uid"], dependency["uid"]}


def test_concurrent_admission_is_one_run_and_oversized_plan_creates_nothing(graph_app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    f = graph_app
    payload = {"admission_uid": str(uuid4()), "execution_uid": str(uuid4()), "graph_plan": f.plan}
    path = f"/time-index-table-updates/{f.updates['shared']}/set-start-of-execution/"
    with monkeypatch.context() as small:
        small.setattr("metatables.api.backend.persistence.run_graphs.MAX_SNAPSHOT_BYTES", 20)
        assert f.http.patch(path, json=payload).status_code == 409
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: f.http.patch(path, json=payload), range(4)))
    assert all(response.status_code == 201 for response in responses), [response.text for response in responses]
    assert len({response.json()['table_update_run']['uid'] for response in responses}) == 1
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 1
        assert session.scalar(select(func.count()).select_from(UpdateInvocation)) == 1


def test_a_dependencies_only_invocation_skips_its_heads_without_running_them(graph_app):
    f = graph_app
    shared, _ = start(f, "shared", plan={**f.plan, "update_only_tree": True})
    finish(f, "shared", shared)
    for name in ("first", "second"):
        run, _ = start(f, name, shared)
        finish(f, name, run, close=name == "second")
    current = graph(f, shared)
    assert current['outcome'] == 'succeeded'
    assert states(current) == {"root": "skipped", "first": "succeeded", "second": "succeeded", "shared": "succeeded"}
    root_node = next(node for node in current['nodes'] if node['id'] == current['head_ids'][0])
    assert root_node['reason'] == 'dependencies_only' and root_node['run_uid'] is None
    # The head was never executed: it has no run and is not recorded as updated.
    assert f.http.get("/table-update-runs/", params={"table_update_uid": str(f.updates["root"])}).json()["count"] == 0
    with Session(f.engine) as session:
        assert session.get(UpdateDetails, f.updates["root"]).last_update is None
        assert session.get(UpdateDetails, f.updates["first"]).last_update is not None


def test_the_starter_closes_an_invocation_its_runner_left_open(graph_app):
    f = graph_app
    shared, _ = start(f, "shared")
    close = f"/update-invocations/{shared['invocation_uid']}/close/"
    # A node is still running, and another caller is not the starter.
    assert f.http.patch(close).status_code == 409
    finish(f, "shared", shared)
    stranger = f.make()
    stranger.app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(uuid4(), True, frozenset())
    with stranger:
        assert stranger.patch(close).status_code == 404
    assert graph(f, shared)["outcome"] == "unfinished"
    closed = f.http.patch(close)
    assert closed.status_code == 200 and closed.json()["outcome"] == "failed"
    assert states(graph(f, shared)) == {"root": "not_run", "first": "not_run", "second": "not_run", "shared": "succeeded"}
    assert f.http.patch(close).json() == closed.json()
    # A closed invocation admits nothing more.
    assert f.http.patch(f"/time-index-table-updates/{f.updates['first']}/set-start-of-execution/", json={
        "admission_uid": str(uuid4()), "invocation_uid": shared["invocation_uid"], "execution_uid": shared["execution_uid"]}).status_code == 409


def test_an_invocation_is_deleted_with_the_last_of_its_heads(graph_app):
    f = graph_app
    shared, _ = start(f, "shared", plan=plan_of(f, "first", "second", "shared"))
    finish(f, "shared", shared)
    for name in ("first", "second"):
        run, _ = start(f, name, shared)
        finish(f, name, run, close=name == "second")
    assert f.http.delete(f"/time-index-table-updates/{f.updates['first']}/").status_code == 204
    # One head is left, so the invocation is: the deleted node is no longer shown.
    kept = graph(f, shared)
    assert states(kept) == {"second": "succeeded", "shared": "succeeded"} and kept["partial"]
    assert f.http.delete(f"/time-index-table-updates/{f.updates['second']}/").status_code == 204
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateInvocation)) == 0
        assert session.scalars(select(UpdateRun.invocation_uid)).all() == [None]
    assert graph(f, shared)["availability"] == "unavailable"


def test_a_node_another_run_holds_names_that_run_and_is_admitted_after_it(graph_app, monkeypatch):
    # A dependency another process was updating once failed the dependent run with an
    # untyped 409 (MetaTables #148); the refusal now names the holding run.
    from urllib.parse import urlsplit

    from metatables.models import base
    from metatables.models.base import UpdateExecutionActiveError
    from metatables.models.updates import TimeIndexTableUpdate

    f = graph_app
    holder, _ = start(f, "first", plan={**plan_of(f, "first"), "update_tree": False})
    shared, admission = start(f, "shared")
    finish(f, "shared", shared)
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18794")
    monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(base, "make_request", lambda *, r_type, url, payload=None, **kw: f.http.request(
        r_type, urlsplit(url).path, json=(payload or {}).get("json")))
    first = TimeIndexTableUpdate.model_construct(uid=str(f.updates["first"]), update_hash="first")
    with pytest.raises(UpdateExecutionActiveError) as refused:
        first.set_start_of_execution(admission_uid=str(uuid4()), execution_uid=admission["execution_uid"],
                                     invocation_uid=shared["invocation_uid"])
    assert refused.value.run_uid == holder["uid"]
    assert refused.value.payload["detail"] == {"code": "update_execution_active",
        "message": "Update execution is already active", "execution_run_uid": holder["uid"]}
    node = next(node for node in graph(f, shared)["nodes"] if node["id"] == f"update:{f.updates['first']}")
    assert node["state"] == "pending" and node["run_uid"] is None
    finish(f, "first", holder, close=True)
    again, _ = start(f, "first", shared)
    node = next(node for node in graph(f, shared)["nodes"] if node["id"] == f"update:{f.updates['first']}")
    assert node["run_uid"] == again["uid"]
    # A first start that is refused the same way opens no invocation.
    with Session(f.engine) as session:
        before = session.scalar(select(func.count()).select_from(UpdateInvocation))
    with pytest.raises(UpdateExecutionActiveError) as refused:
        first.set_start_of_execution(admission_uid=str(uuid4()), execution_uid=str(uuid4()),
                                     graph_plan={**plan_of(f, "first"), "update_tree": False})
    assert refused.value.run_uid == again["uid"]
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateInvocation)) == before


def _holder_state(ended=False, failed=False, job_run_uid="a-job-run"):
    """What a read of the holding run answers; ``job_run_uid=None`` for a run outside a Job run."""
    return SimpleNamespace(update_time_end="ended" if ended else None, error_on_update=failed,
                           log_capture={"mode": "hosted", "job_run_uid": job_run_uid} if job_run_uid else None)


def _held_node(monkeypatch, outcomes, head=False):
    """A runner whose node another run holds once, and the holder's polled states (#148, #153)."""
    from metatables.models.base import UpdateExecutionActiveError
    from metatables.updaters import job_mode, runner

    holder = str(uuid4())
    polls = iter(outcomes)
    monkeypatch.setattr(runner.TableUpdateRun, "get", classmethod(lambda cls, pk: next(polls)))
    # The platform says the holder's Job run is alive.
    monkeypatch.setattr(job_mode, "_job_run_active", lambda job_run_uid: True)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    attempts = []

    def start_update(override_update_stats=None):
        # A head keeps the frame it was given across the wait; a dependency has none.
        assert override_update_stats == ("stats" if head else None)
        attempts.append(holder)
        if len(attempts) == 1:
            raise UpdateExecutionActiveError("Update execution is already active", run_uid=holder)
        return False, None
    me = SimpleNamespace(logger=SimpleNamespace(info=lambda *args, **kwargs: None),
                         _heads={"shared"} if head else set(), override_update_stats="stats")
    node = SimpleNamespace(_start_update=start_update, updater=SimpleNamespace(update_hash="interpolatedprices_shared"))
    return runner, me, node, holder, attempts


@pytest.mark.parametrize("head", [False, True])
def test_a_node_waits_for_the_run_that_holds_it_then_starts_it(monkeypatch, head):
    runner, me, node, holder, attempts = _held_node(monkeypatch, [_holder_state(), _holder_state(ended=True)], head)
    assert runner.UpdateRunner._start_node(me, node, "shared") == (False, None)
    assert len(attempts) == 2


@pytest.mark.parametrize("head, subject", [(False, "Dependency shared"), (True, "Update interpolatedprices_shared")])
def test_a_node_fails_naming_a_holder_that_failed_or_outlasted_the_wait(monkeypatch, head, subject):
    from metatables.updaters import runner
    error = runner.UpdateHeldError if head else runner.DependencyUpdateError
    runner, me, node, holder, attempts = _held_node(monkeypatch, [_holder_state(ended=True, failed=True)], head)
    with pytest.raises(error, match=f"^{subject} failed in run {holder}"):
        runner.UpdateRunner._start_node(me, node, "shared")
    assert len(attempts) == 1
    runner, me, node, holder, attempts = _held_node(monkeypatch, [_holder_state()], head)
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    with pytest.raises(error, match=f"still being updated by run {holder}"):
        runner.UpdateRunner._start_node(me, node, "shared")


@pytest.mark.parametrize("head, subject", [(False, "Dependency shared"), (True, "Update interpolatedprices_shared")])
def test_a_node_does_not_wait_for_a_holder_with_no_job_run(monkeypatch, head, subject):
    """Nothing can tell whether a run outside a Job run is alive: the node fails at once, naming it."""
    from metatables.updaters import runner
    error = runner.UpdateHeldError if head else runner.DependencyUpdateError
    # One read of the holder; a second would exhaust the polls.
    runner, me, node, holder, attempts = _held_node(monkeypatch, [_holder_state(job_run_uid=None)], head)
    slept = []
    monkeypatch.setattr(runner.time, "sleep", slept.append)
    with pytest.raises(error, match=f"^{subject} is held by run {holder}, which has no Job run"):
        runner.UpdateRunner._start_node(me, node, "shared")
    assert len(attempts) == 1 and not slept


def test_an_opened_invocation_admits_its_starter_and_the_user_it_names(graph_app):
    """A run whose nodes execute in Job runs opens its invocation before any node starts (ADR 0032)."""
    f = graph_app
    node_user = TrustedActorFacts(uuid4(), True, frozenset())
    body = {"invocation_uid": str(uuid4()), "graph_plan": f.plan, "execution_uid": str(uuid4()),
            "job_run_uid": str(uuid4()), "node_runner_user_uid": str(node_user.user_uid)}
    opened = f.http.post("/update-invocations/", json=body)
    assert opened.status_code == 201, opened.text
    assert opened.json()["uid"] == body["invocation_uid"] and opened.json()["outcome"] == "unfinished"
    assert opened.json()["job_run_uid"] == body["job_run_uid"]
    # A repeated request opens nothing twice; another request cannot reuse the uid.
    assert f.http.post("/update-invocations/", json=body).json() == opened.json()
    assert f.http.post("/update-invocations/", json={**body, "execution_uid": "another"}).status_code == 409
    with Session(f.engine) as session:
        saved = session.scalars(select(UpdateInvocation)).one()
        assert saved.node_runner_user_uid == node_user.user_uid and saved.started_by_user_uid == f.actor.user_uid
        # Opening starts no node.
        assert not session.scalars(select(UpdateRun)).all()
    whole = f.http.get(f"/update-invocations/{body['invocation_uid']}/graph/").json()
    assert set(states(whole).values()) == {"pending"}

    def start_as(client, name, **changes):
        return client.patch(f"/time-index-table-updates/{f.updates[name]}/set-start-of-execution/", json={
            "admission_uid": str(uuid4()), "invocation_uid": body["invocation_uid"],
            "execution_uid": body["execution_uid"], **changes})

    # Both other users hold the table roles; only the invocation tells them apart.
    other_user = TrustedActorFacts(uuid4(), True, frozenset())
    with Session(f.engine) as session:
        for table_uid in f.tables.values():
            for user in (node_user, other_user):
                GrantRepository(session).set_table_grant(
                    table_uid=table_uid, principal_kind="user", principal_uid=user.user_uid, role="owner")
        session.commit()
    node, stranger = f.make(), f.make()
    node.app.dependency_overrides[trusted_actor_facts] = lambda: node_user
    stranger.app.dependency_overrides[trusted_actor_facts] = lambda: other_user
    with node, stranger:
        # Neither the starter nor the named user; the right user with another execution UUID.
        assert start_as(stranger, "shared").status_code == 409
        assert start_as(node, "shared", execution_uid="another").status_code == 409
        # A node whose dependencies have not succeeded is refused, whoever starts it.
        assert start_as(node, "root").status_code == 409
        shared = start_as(node, "shared")
        assert shared.status_code == 201, shared.text
        run = shared.json()["table_update_run"]
        assert run["invocation_uid"] == body["invocation_uid"]
        ended = node.patch(f"/time-index-table-updates/{f.updates['shared']}/set-end-of-execution/",
                           json={"table_update_run_uid": run["uid"], "error_on_update": False})
        assert ended.status_code == 200, ended.text
        # The starter still runs nodes itself, and only the starter closes.
        first, _ = start(f, "first", {"invocation_uid": body["invocation_uid"], "execution_uid": body["execution_uid"]})
        finish(f, "first", first)
        assert node.patch(f"/update-invocations/{body['invocation_uid']}/close/").status_code == 404
    closed = f.http.patch(f"/update-invocations/{body['invocation_uid']}/close/")
    assert closed.status_code == 200 and closed.json()["outcome"] == "failed"
    assert states(f.http.get(f"/update-invocations/{body['invocation_uid']}/graph/").json()) == {
        "root": "not_run", "first": "succeeded", "second": "not_run", "shared": "succeeded"}


def test_an_in_process_invocation_names_no_other_user(graph_app):
    f = graph_app
    shared, _ = start(f, "shared")
    with Session(f.engine) as session:
        assert session.get(UpdateInvocation, UUID(shared["invocation_uid"])).node_runner_user_uid is None


def test_only_admitting_a_plan_takes_the_catalog_lock(graph_app, monkeypatch):
    # A start or end under the catalog lock waited for every data request in the
    # deployment and held all of them off; only edge registration needs it (MetaTables #167).
    from metatables.api.backend.backends.registry import engine_descriptor

    f = graph_app
    catalog = engine_descriptor(f.engine.dialect.name).catalog
    exclusive, taken = catalog.lock, []
    monkeypatch.setattr(catalog, "lock", lambda session: (taken.append("exclusive"), exclusive(session))[1])
    # SQLite's shared guard is its writer lock, so the original lock stands in for it.
    monkeypatch.setattr(catalog, "lock_shared", lambda session, write=False: (taken.append("shared"), exclusive(session))[1])

    def requests(send):
        taken.clear()
        result = send()
        return result, list(taken)

    (shared, _), locks = requests(lambda: start(f, "shared"))
    assert locks == ["exclusive"]
    assert requests(lambda: finish(f, "shared", shared))[1] == ["shared"]
    (first, _), locks = requests(lambda: start(f, "first", shared))
    assert locks == ["shared"]
    assert requests(lambda: finish(f, "first", first))[1] == ["shared"]
    closed, locks = requests(lambda: f.http.patch(f"/update-invocations/{shared['invocation_uid']}/close/"))
    assert closed.status_code == 200 and locks == ["shared"]
    assert states(graph(f, shared)) == {"root": "not_run", "first": "succeeded", "second": "not_run", "shared": "succeeded"}


def test_a_row_lock_is_named_on_every_engine():
    # SQLAlchemy renders with_for_update() as nothing on SQL Server, where the run's
    # row locks would otherwise lock nothing (MetaTables #167).
    from sqlalchemy.dialects import mssql, mysql, postgresql

    from metatables.api.backend.persistence.locking import lock_row

    sent = []

    class Recorder:
        def scalars(self, statement):
            sent.append(statement)
            return SimpleNamespace(one_or_none=lambda: None)

    assert lock_row(Recorder(), UpdateDetails, uuid4()) is None
    sql = {dialect.name: " ".join(str(sent[0].compile(dialect=dialect)).split())
           for dialect in (postgresql.dialect(), mysql.dialect(), mssql.dialect())}
    assert sql["postgresql"].endswith("FOR UPDATE") and sql["mysql"].endswith("FOR UPDATE"), sql
    assert "FROM update_details WITH (XLOCK, ROWLOCK)" in sql["mssql"], sql


def test_runs_and_invocations_record_the_trace_of_the_request_that_started_them(graph_app):
    """The API stores the platform trace of a start or an open request, and finds runs by it (ADR 0034)."""
    f = graph_app
    path = "/time-index-table-updates/{}/set-start-of-execution/"
    trace, other = uuid4().hex, uuid4().hex
    started = f.http.patch(path.format(f.updates["shared"]), headers=traced(trace), json={
        "admission_uid": str(uuid4()), "execution_uid": "execution", "graph_plan": f.plan})
    assert started.status_code == 201, started.text
    shared = started.json()["table_update_run"]
    assert (shared["execution_uid"], shared["trace_id"]) == ("execution", trace)
    finish(f, "shared", shared)
    # Each node records the trace of its own start, such as its Job run's; none outside a trace.
    nodes = {}
    for name, headers in (("first", traced(other)), ("second", {})):
        response = f.http.patch(path.format(f.updates[name]), headers=headers, json={
            "admission_uid": str(uuid4()), "invocation_uid": shared["invocation_uid"], "execution_uid": "execution"})
        assert response.status_code == 201, response.text
        nodes[name] = response.json()["table_update_run"]
    assert (nodes["first"]["trace_id"], nodes["second"]["trace_id"]) == (other, None)

    runs = f.http.get("/table-update-runs/", params={"trace_id": trace}).json()
    assert [run["uid"] for run in runs["results"]] == [shared["uid"]]
    invocations = f.http.get("/update-invocations/", params={"trace_id": trace}).json()
    assert [(row["uid"], row["trace_id"]) for row in invocations["results"]] == [(shared["invocation_uid"], trace)]
    assert f.http.get("/update-invocations/", params={"trace_id": other}).json()["count"] == 0
    for listing in ("/table-update-runs/", "/update-invocations/"):
        assert f.http.get(listing, params={"trace_id": "not-a-trace"}).status_code == 422

    body = {"invocation_uid": str(uuid4()), "graph_plan": f.plan, "execution_uid": str(uuid4())}
    opened = f.http.post("/update-invocations/", headers=traced(other), json=body)
    assert opened.status_code == 201, opened.text
    assert opened.json()["trace_id"] == other
