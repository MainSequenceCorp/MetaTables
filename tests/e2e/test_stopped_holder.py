"""A waiting run ends a holder whose Job run stopped without reporting (ADR 0036, MetaTables #175)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.catalog.test_migration import catalog, empty_catalog  # noqa: F401
from tests.e2e.test_run_graphs import _held_node, graph, graph_app, start, states  # noqa: F401


def _holder(job_run_uid, ended=False, failed=False):
    return SimpleNamespace(update_time_end="ended" if ended else None, error_on_update=failed,
                           log_capture={"mode": "hosted", "job_run_uid": job_run_uid} if job_run_uid else None)


def _waiting(monkeypatch, outcomes, job_run_active, head=False):
    """A held node whose runner may ask the platform about the holder's Job run."""
    from metatables.updaters import job_mode

    runner, me, node, holder, attempts = _held_node(monkeypatch, outcomes, head)
    asked, ended = [], []

    def active(job_run_uid):
        asked.append(job_run_uid)
        if isinstance(job_run_active, Exception):
            raise job_run_active
        return job_run_active

    def set_end_of_execution(**request):
        ended.append(request)

    monkeypatch.setattr(job_mode, "_job_run_active", active)
    me.logger.warning = lambda *args, **kwargs: None
    node.updater.table_update = SimpleNamespace(set_end_of_execution=set_end_of_execution)
    return runner, me, node, holder, attempts, asked, ended


@pytest.mark.parametrize("head", [False, True])
def test_a_holder_whose_job_run_stopped_is_ended_as_failed_and_the_node_starts(monkeypatch, head):
    job_run = str(uuid4())
    # Read while waiting, read again before ending it, read after ending it.
    polls = [_holder(job_run), _holder(job_run), _holder(job_run, ended=True, failed=True)]
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, polls, job_run_active=False, head=head)
    assert runner.UpdateRunner._start_node(me, node, "shared") == (False, None)
    assert asked == [job_run] and len(attempts) == 2
    assert ended == [{"table_update_run_uid": holder, "error_on_update": True, "reason": "process_stopped",
                      "threaded_request": False, "timeout": runner.END_STOPPED_HOLDER_TIMEOUT}]


def test_a_live_holder_is_waited_for_and_asked_about_once_a_period(monkeypatch):
    job_run = str(uuid4())
    polls = [_holder(job_run), _holder(job_run), _holder(job_run, ended=True)]
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, polls, job_run_active=True)
    assert runner.UpdateRunner._start_node(me, node, "shared") == (False, None)
    # Three reads of the holder inside one liveness period cost one platform read.
    assert asked == [job_run] and not ended and len(attempts) == 2


def test_a_holder_the_platform_does_not_show_is_waited_for(monkeypatch):
    job_run = str(uuid4())
    refused = PermissionError("No JobRun matches the given query.")
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, [_holder(job_run)], job_run_active=refused)
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    with pytest.raises(runner.DependencyUpdateError, match=f"still being updated by run {holder}"):
        runner.UpdateRunner._start_node(me, node, "shared")
    assert asked == [job_run] and not ended


def test_a_holder_with_no_job_run_costs_no_platform_read(monkeypatch):
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, [_holder(None)], job_run_active=False)
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    with pytest.raises(runner.DependencyUpdateError, match="still being updated"):
        runner.UpdateRunner._start_node(me, node, "shared")
    assert not asked and not ended


def test_a_holder_that_reported_its_end_meanwhile_is_not_ended_again(monkeypatch):
    job_run = str(uuid4())
    # Its Job run is over, and the second read shows it reported a failure itself.
    polls = [_holder(job_run), _holder(job_run, ended=True, failed=True)]
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, polls, job_run_active=False)
    with pytest.raises(runner.DependencyUpdateError, match=f"failed in run {holder}"):
        runner.UpdateRunner._start_node(me, node, "shared")
    assert not ended and len(attempts) == 1


def test_an_end_another_waiter_made_first_is_read_not_repeated(monkeypatch):
    job_run = str(uuid4())
    polls = [_holder(job_run), _holder(job_run), _holder(job_run, ended=True, failed=True)]
    runner, me, node, holder, attempts, asked, ended = _waiting(monkeypatch, polls, job_run_active=False)

    def refused(**request):
        raise RuntimeError("Run is not the active execution of this update")

    node.updater.table_update.set_end_of_execution = refused
    # The next read shows the run ended as failed, by whoever ended it.
    with pytest.raises(runner.DependencyUpdateError, match=f"failed in run {holder}"):
        runner.UpdateRunner._start_node(me, node, "shared")


def _end_stopped(f, name, run, **changes):
    return f.http.patch(f"/time-index-table-updates/{f.updates[name]}/set-end-of-execution/", json={
        "table_update_run_uid": run["uid"], "error_on_update": True, "reason": "process_stopped", **changes})


def _reasons(saved):
    return {node["label"]: node.get("reason") for node in saved["nodes"] if node["kind"] == "update"}


@pytest.mark.parametrize("job_run", [str(uuid4()), None], ids=["job-run", "no-job-run"])
def test_ending_a_stopped_run_closes_the_invocation_its_process_ran(graph_app, job_run):
    f = graph_app
    shared, _ = start(f, "shared", **({"job_run_uid": job_run} if job_run else {}))
    # A reason is for a failed run only.
    assert _end_stopped(f, "shared", shared, error_on_update=False).status_code == 409
    assert _end_stopped(f, "shared", shared).status_code == 200
    saved = graph(f, shared)
    # The invocation ran in the process that stopped: nothing is left to run the rest.
    assert saved["outcome"] == "failed"
    assert states(saved) == {"shared": "failed", "first": "blocked", "second": "blocked", "root": "blocked"}
    assert _reasons(saved)["shared"] == "process_stopped"
    # The update is free: the next start is admitted at once.
    start(f, "shared")
    # Ending it again answers the same; it cannot become a success.
    assert _end_stopped(f, "shared", shared).status_code == 200
    assert _end_stopped(f, "shared", shared, error_on_update=False, reason=None).status_code == 409


def test_ending_a_stopped_node_leaves_an_invocation_another_process_runs(graph_app):
    """In Job mode the orchestrator runs the invocation and each node has its own Job run (ADR 0032)."""
    f = graph_app
    opened = {"invocation_uid": str(uuid4()), "graph_plan": f.plan, "execution_uid": str(uuid4()),
              "job_run_uid": str(uuid4()), "node_runner_user_uid": str(f.actor.user_uid)}
    assert f.http.post("/update-invocations/", json=opened).status_code == 201
    node, _ = start(f, "shared", invocation=opened, job_run_uid=str(uuid4()))
    assert _end_stopped(f, "shared", node).status_code == 200
    saved = graph(f, node)
    assert saved["outcome"] == "unfinished"
    assert states(saved)["shared"] == "failed" and _reasons(saved)["shared"] == "process_stopped"


def test_an_ordinary_failure_keeps_its_reason_and_its_invocation_open(graph_app):
    f = graph_app
    shared, _ = start(f, "shared", job_run_uid=str(uuid4()))
    ended = f.http.patch(f"/time-index-table-updates/{f.updates['shared']}/set-end-of-execution/",
                         json={"table_update_run_uid": shared["uid"], "error_on_update": True})
    assert ended.status_code == 200
    saved = graph(f, shared)
    assert saved["outcome"] == "unfinished" and _reasons(saved)["shared"] == "calculation_failed"
