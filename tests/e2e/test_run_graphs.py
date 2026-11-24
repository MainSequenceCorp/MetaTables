"""Actual migrated catalogs, HTTP admission and historical graph isolation."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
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
from metatables.api.backend.persistence.models import UpdateRun, UpdateRunGraph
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


def start(f, name="root", root=None, plan=None, **extra):
    payload = {"admission_uid": str(uuid4()), "trace_id": root["trace_id"] if root else str(uuid4()), **extra}
    payload.update({"root_run_uid": root["uid"]} if root else {"graph_plan": plan if plan is not None else f.plan})
    response = f.http.patch(f"/time-index-table-updates/{f.updates[name]}/set-start-of-execution/", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["table_update_run"], payload


def progress(f, run, state="running", reason=None):
    response = f.http.patch(f"/table-update-runs/{run['uid']}/node-state/", json={"state": state, "reason": reason})
    assert response.status_code == 200, response.text


def finish(f, name, run, error=False):
    response = f.http.patch(f"/time-index-table-updates/{f.updates[name]}/set-end-of-execution/",
        json={"table_update_run_uid": run["uid"], "error_on_update": error})
    assert response.status_code == 200, response.text


def graph(f, run):
    response = f.http.get(f"/table-update-runs/{run['uid']}/graph/")
    assert response.status_code == 200, response.text
    return response.json()


def test_history_preserves_topology_and_each_invocations_states(graph_app):
    f = graph_app
    root, admission = start(f, job_run_uid=str(uuid4()))
    retry = f.http.patch(f"/time-index-table-updates/{f.updates['root']}/set-start-of-execution/", json=admission)
    assert retry.status_code == 201 and retry.json()["table_update_run"]["uid"] == root["uid"]
    shared, _ = start(f, "shared", root)
    progress(f, shared)
    finish(f, "shared", shared)
    first, _ = start(f, "first", root)
    progress(f, first)
    finish(f, "first", first, error=True)
    finish(f, "root", root, error=True)
    original = graph(f, root)
    states = {node["label"]: node for node in original["nodes"] if node["kind"] == "update"}
    assert {name: node["state"] for name, node in states.items()} == {
        "root": "blocked", "first": "failed", "second": "not_run", "shared": "succeeded"}
    assert states["root"]["started_at"] is None and states["second"]["run_uid"] is None
    # Each attempted node carries its run record's window around the calculation window.
    for name, run in (("root", root), ("shared", shared), ("first", first)):
        record = f.http.get(f"/table-update-runs/{run['uid']}/").json()
        assert states[name]["attempt_started_at"] == record["update_time_start"]
        assert states[name]["attempt_ended_at"] == record["update_time_end"] is not None
    assert states["second"]["attempt_started_at"] is None and states["second"]["attempt_ended_at"] is None
    assert original["outcome"] == "failed" and original["job_run_uid"] == admission["job_run_uid"]
    assert graph(f, first)["root_run_uid"] == root["uid"]
    with Session(f.engine) as session:
        UpdateRepository(session).clear_dependencies(update_uid=f.updates["root"])
        session.commit()
    root_only = {"update_tree": True, "nodes": [{"update_uid": str(f.updates["root"]), "update_hash": "root"}]}
    newer, _ = start(f, plan=root_only)
    progress(f, newer)
    finish(f, "root", newer)
    # Replaying old completion must not alter the newer result or current details.
    finish(f, "root", root, error=True)
    assert graph(f, root) == original
    assert len([node for node in graph(f, newer)["nodes"] if node["kind"] == "update"]) == 1
    with f.make() as restarted:
        assert restarted.get(f"/table-update-runs/{root['uid']}/graph/").json() == original
    failed = f.http.get("/table-update-runs/", params={"root_only": True, "outcome": "failed", "limit": 1}).json()
    assert failed["count"] == 1 and failed["results"][0]["uid"] == root["uid"]
    all_runs = f.http.get("/table-update-runs/", params={"root_only": True}).json()
    assert all_runs["count"] == 2 and all_runs["results"][0]["uid"] == newer["uid"]
    # Table history includes dependency attempts, rather than only root runs.
    table_history = f.http.get("/table-update-runs/", params={
        "output_table_uid": str(f.tables["first"]), "limit": 1}).json()
    assert table_history["count"] == 1
    assert table_history["results"][0]["uid"] == first["uid"]
    assert table_history["results"][0]["root_run_uid"] == root["uid"]
    root_history = f.http.get("/table-update-runs/", params={
        "output_table_uid": str(f.tables["root"]), "limit": 1, "offset": 1}).json()
    assert root_history["count"] == 2 and root_history["results"][0]["uid"] == root["uid"]
    assert f.http.get("/table-update-runs/", params={"output_table_uid": str(uuid4())}).json()["count"] == 0
    assert f.http.get("/table-update-runs/", params={"output_table_uid": "invalid"}).status_code == 422
    for query in ({"outcome": "invented"}, {"start_time": "2026-09-29"},
                  {"start_time": "2026-09-29T00:00:00Z", "end_time": "2026-09-28T00:00:00Z"}):
        assert f.http.get("/table-update-runs/", params=query).status_code == 422


def test_invalid_admissions_roll_back_and_do_not_borrow_previous_states(graph_app):
    f = graph_app
    bad = deepcopy(f.plan)
    bad["nodes"] = bad["nodes"][:-1]
    response = f.http.patch(f"/time-index-table-updates/{f.updates['root']}/set-start-of-execution/",
        json={"admission_uid": str(uuid4()), "graph_plan": bad})
    assert response.status_code == 409
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 0
        assert session.scalar(select(func.count()).select_from(UpdateRunGraph)) == 0
    root, request = start(f)
    response = f.http.patch(f"/time-index-table-updates/{f.updates['root']}/set-start-of-execution/",
        json={**request, "trace_id": "different"})
    assert response.status_code == 409
    assert f.http.patch(f"/table-update-runs/{root['uid']}/node-state/", json={"state": "running"}).status_code == 409
    assert f.http.patch(f"/time-index-table-updates/{f.updates['first']}/set-start-of-execution/",
        json={"admission_uid": str(uuid4()), "root_run_uid": root["uid"], "trace_id": root["trace_id"]}).status_code == 409
    shared, request = start(f, "shared", root)
    assert f.http.patch(f"/time-index-table-updates/{f.updates['shared']}/set-start-of-execution/", json=request).status_code == 201
    assert f.http.patch(f"/time-index-table-updates/{f.updates['shared']}/set-start-of-execution/",
        json={**request, "admission_uid": str(uuid4())}).status_code == 409
    # Loss of the producer does not fabricate completion on restart.
    with f.make() as restarted:
        result = restarted.get(f"/table-update-runs/{root['uid']}/graph/").json()
        assert result["outcome"] == "unfinished"
        assert not any(node.get("state") == "succeeded" for node in result["nodes"])


def test_disabled_dependencies_skip_and_live_visibility(graph_app):
    f = graph_app
    plan = {**f.plan, "update_tree": False, "nodes": [f.plan["nodes"][0]]}
    root, _ = start(f, plan=plan)
    progress(f, root, "skipped", "up_to_date")
    finish(f, "root", root)
    current = graph(f, root)
    assert [node["state"] for node in current["nodes"] if node["kind"] == "update"] == ["skipped"]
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
    assert f.http.get("/table-update-runs/", params={"root_only": True}).json()["count"] == 0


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
    assert history["results"][0]["root_run_uid"] is None
    assert history["results"][0]["graph_availability"] == "unavailable"
    # Graphless history names the updater class like graphs do, not its hash.
    assert history["results"][0]["updater_label"] == "root"
    assert f.http.get(f"/table-update-runs/{run['uid']}/").json()["updater_label"] == "root"
    assert f.http.get("/table-update-runs/", params={"root_only": True}).json()["count"] == 0
    root, _ = start(f)
    dependency, _ = start(f, "shared", root)
    history = f.http.get("/table-update-runs/", params={"root_only": True, "limit": 1}).json()
    assert history["count"] == 1
    assert history["results"][0]["uid"] == root["uid"]
    all_runs = f.http.get("/table-update-runs/").json()
    assert all_runs["count"] == 3
    assert {r["uid"] for r in all_runs["results"]} == {root["uid"], dependency["uid"], run["uid"]}
    older = f.http.get("/table-update-runs/", params={"limit": 1, "offset": 2}).json()
    assert older["count"] == 3 and older["results"][0]["uid"] == run["uid"]
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=f.tables["root"],
            principal_kind="user", principal_uid=f.actor.user_uid)
        session.commit()
    assert f.http.get("/table-update-runs/", params={"root_only": True}).json()["count"] == 0
    remaining = f.http.get("/table-update-runs/").json()
    assert remaining["count"] == 1 and remaining["results"][0]["uid"] == dependency["uid"]


def test_concurrent_admission_is_one_run_and_oversized_plan_creates_nothing(graph_app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    f = graph_app
    payload = {"admission_uid": str(uuid4()), "trace_id": str(uuid4()), "graph_plan": f.plan}
    path = f"/time-index-table-updates/{f.updates['root']}/set-start-of-execution/"
    with monkeypatch.context() as small:
        small.setattr("metatables.api.backend.persistence.run_graphs.MAX_SNAPSHOT_BYTES", 20)
        assert f.http.patch(path, json=payload).status_code == 409
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: f.http.patch(path, json=payload), range(4)))
    assert all(response.status_code == 201 for response in responses), [response.text for response in responses]
    assert len({response.json()['table_update_run']['uid'] for response in responses}) == 1
    with Session(f.engine) as session:
        assert session.scalar(select(func.count()).select_from(UpdateRun)) == 1


def test_dependency_only_root_and_readers_cannot_record_progress(graph_app):
    f = graph_app
    root, _ = start(f, plan={**f.plan, "update_only_tree": True})
    for name in ("shared", "first", "second"):
        run, _ = start(f, name, root)
        progress(f, run)
        finish(f, name, run)
    progress(f, root, "skipped", "dependencies_only")
    finish(f, "root", root)
    current = graph(f, root)
    assert current['outcome'] == 'succeeded'
    root_node = next(node for node in current['nodes'] if node['id'] == current['root_id'])
    assert root_node['state'] == 'skipped' and root_node['started_at'] is None
    with Session(f.engine) as session:
        GrantRepository(session).set_table_grant(table_uid=f.tables['root'], principal_kind='user',
            principal_uid=f.actor.user_uid,
            role="data_viewer")
        session.commit()
    assert graph(f, root)['outcome'] == 'succeeded'
    assert f.http.patch(f"/table-update-runs/{root['uid']}/node-state/", json={'state': 'running'}).status_code == 404


def test_a_dependency_another_run_holds_names_that_run_and_is_admitted_after_it(graph_app, monkeypatch):
    # A dependency another process was updating once failed the dependent run with an
    # untyped 409 (MetaTables #148); the refusal now names the holding run.
    from urllib.parse import urlsplit

    from metatables.models import base
    from metatables.models.base import UpdateExecutionActiveError
    from metatables.models.updates import TimeIndexTableUpdate

    f = graph_app
    alone = {"update_tree": True, "nodes": [{"update_uid": str(f.updates["shared"]), "update_hash": "shared"}]}
    holder, _ = start(f, "shared", plan=alone)
    root, admission = start(f)
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18794")
    monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(base, "make_request", lambda *, r_type, url, payload=None, **kw: f.http.request(
        r_type, urlsplit(url).path, json=(payload or {}).get("json")))
    shared = TimeIndexTableUpdate.model_construct(uid=str(f.updates["shared"]), update_hash="shared")
    with pytest.raises(UpdateExecutionActiveError) as refused:
        shared.set_start_of_execution(admission_uid=str(uuid4()), trace_id=admission["trace_id"],
                                      root_run_uid=root["uid"])
    assert refused.value.run_uid == holder["uid"]
    assert refused.value.payload["detail"] == {"code": "update_execution_active",
        "message": "Update execution is already active", "execution_run_uid": holder["uid"]}
    node = next(node for node in graph(f, root)["nodes"] if node["id"] == f"update:{f.updates['shared']}")
    assert node["state"] == "pending" and node["run_uid"] is None
    progress(f, holder)
    finish(f, "shared", holder)
    again, _ = start(f, "shared", root)
    node = next(node for node in graph(f, root)["nodes"] if node["id"] == f"update:{f.updates['shared']}")
    assert node["run_uid"] == again["uid"]


def _dependency_runner(monkeypatch, outcomes):
    """A runner whose dependency is held by another run once, and the holder's polled states."""
    from metatables.models.base import UpdateExecutionActiveError
    from metatables.updaters import runner

    holder = str(uuid4())
    polls = iter(outcomes)
    monkeypatch.setattr(runner.TableUpdateRun, "get", classmethod(lambda cls, pk: next(polls)))
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    attempts = []

    def start_update():
        attempts.append(holder)
        if len(attempts) == 1:
            raise UpdateExecutionActiveError("Update execution is already active", run_uid=holder)
        return False, None
    me = SimpleNamespace(logger=SimpleNamespace(info=lambda *args, **kwargs: None))
    return runner, me, SimpleNamespace(_start_update=start_update), holder, attempts


def test_a_dependency_run_waits_for_the_run_that_holds_it_then_starts_it(monkeypatch):
    running, ended = (SimpleNamespace(update_time_end=end, error_on_update=False) for end in (None, "ended"))
    runner, me, dependency, holder, attempts = _dependency_runner(monkeypatch, [running, ended])
    assert runner.UpdateRunner._start_dependency(me, dependency, "shared") == (False, None)
    assert len(attempts) == 2


def test_a_dependency_run_fails_naming_a_holder_that_failed_or_outlasted_the_wait(monkeypatch):
    failed = SimpleNamespace(update_time_end="ended", error_on_update=True)
    runner, me, dependency, holder, attempts = _dependency_runner(monkeypatch, [failed])
    with pytest.raises(runner.DependencyUpdateError, match=f"failed in run {holder}"):
        runner.UpdateRunner._start_dependency(me, dependency, "shared")
    assert len(attempts) == 1
    running = SimpleNamespace(update_time_end=None, error_on_update=False)
    runner, me, dependency, holder, attempts = _dependency_runner(monkeypatch, [running])
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    with pytest.raises(runner.DependencyUpdateError, match=f"still being updated by run {holder}"):
        runner.UpdateRunner._start_dependency(me, dependency, "shared")


def _head_runner(monkeypatch, outcomes):
    """A runner whose own update another run holds once (MetaTables #153)."""
    runner, me, held, holder, attempts = _dependency_runner(monkeypatch, outcomes)
    me.override_update_stats = "stats"
    me.updater = SimpleNamespace(update_hash="interpolatedprices_shared")
    me._start_update = lambda override_update_stats: (
        override_update_stats == "stats" or pytest.fail("override lost"), held._start_update())[1]
    return runner, me, holder, attempts


def test_a_head_run_waits_for_the_run_that_holds_its_update_then_starts_it_again(monkeypatch):
    running, ended = (SimpleNamespace(update_time_end=end, error_on_update=False) for end in (None, "ended"))
    runner, me, holder, attempts = _head_runner(monkeypatch, [running, ended])
    assert runner.UpdateRunner._start_head(me) == (False, None)
    assert len(attempts) == 2


def test_a_head_run_fails_naming_a_holder_that_failed_or_outlasted_the_wait(monkeypatch):
    failed = SimpleNamespace(update_time_end="ended", error_on_update=True)
    runner, me, holder, attempts = _head_runner(monkeypatch, [failed])
    with pytest.raises(runner.UpdateHeldError, match=f"^Update interpolatedprices_shared failed in run {holder}"):
        runner.UpdateRunner._start_head(me)
    assert len(attempts) == 1
    running = SimpleNamespace(update_time_end=None, error_on_update=False)
    runner, me, holder, attempts = _head_runner(monkeypatch, [running])
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    with pytest.raises(runner.UpdateHeldError, match=f"still being updated by run {holder}"):
        runner.UpdateRunner._start_head(me)
