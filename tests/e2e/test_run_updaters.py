"""Several updaters run as one invocation, through the real client and API (ADR 0031)."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from metatables.examples.tutorial import updaters as tutorial
from metatables.updaters import runner
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime  # noqa: F401


class OtherReturns(tutorial.DailyReturns):
    """A second producer of returns: with the same configuration it shares the price update."""

    FAILURE_PROBABILITY = -1.0  # never draws the tutorial's simulated failure


def _pipeline():
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial.operations import seed_assets
    from metatables.examples.tutorial.tables import DailyClose, DailyReturn

    setup_metatables()
    seed_assets()
    other = OtherReturns(
        config=tutorial.ReturnConfig(price_table=DailyClose), output_table=DailyReturn,
        hash_namespace="market-tutorial",
    )
    return tutorial.build_pipeline("returns"), other, tutorial.build_pipeline("volatility")


def _states(graph):
    return {node["label"]: node["state"] for node in graph["nodes"] if node["kind"] == "update"}


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_updaters_that_share_dependencies_run_them_once_in_one_invocation(api_runtime, monkeypatch):
    from metatables import TableUpdateRun, UpdaterOutcome, run_updaters

    returns, other, volatility = _pipeline()
    sent = []
    send = requests.Session.request

    def record(session, method, url, *args, **kwargs):
        if url.startswith(api_runtime.url):
            sent.append(f"{method} {urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]}")
        return send(session, method, url, *args, **kwargs)

    # A scoped patch: undoing the fixture's own patches would point the client elsewhere.
    with monkeypatch.context() as recording:
        recording.setattr(requests.Session, "request", record)
        outcomes = run_updaters([returns, other, volatility])

    assert all(isinstance(outcome, UpdaterOutcome) for outcome in outcomes)
    assert [outcome.updater for outcome in outcomes] == [returns, other, volatility]
    assert [outcome.state for outcome in outcomes] == ["succeeded"] * 3
    assert len(outcomes[0].result) == 66 and outcomes[0].error is None
    # One invocation holds the union: the price update and the returns the volatility
    # reads each ran once, and nothing was sent besides one start and one end per node.
    listed = TableUpdateRun.list_invocations()["results"]
    assert len(listed) == 1 and listed[0]["outcome"] == "succeeded" and listed[0]["node_count"] == 4
    graph = TableUpdateRun.get_invocation_graph(listed[0]["uid"])
    assert _states(graph) == {name: "succeeded" for name in (
        "RecordedPrices", "DailyReturns", "OtherReturns", "RollingVolatility")}
    assert len({node["run_uid"] for node in graph["nodes"] if node["kind"] == "update"}) == 4
    # DailyReturns was passed, but the volatility depends on it: it is an inner node.
    assert sorted(head["label"] for head in listed[0]["heads"]) == ["OtherReturns", "RollingVolatility"]
    assert len(TableUpdateRun.filter(table_update_uid=str(returns.prices.table_update.uid))) == 1
    assert sent.count("PATCH set-start-of-execution") == sent.count("PATCH set-end-of-execution") == 4
    assert not [line for line in sent if line.endswith(("close", "node-state", "dependencies-update-priority"))], sent
    # A first run registers each update with one request, even the prices both returns
    # hold an instance of; the plan registers the edges, and no node reads statistics
    # a dependency's own start or insert answered (MetaTables #162).
    assert sent.count("POST get-or-create") == 4, sent
    assert not [line for line in sent if line.endswith(("update-dependencies", "get-stats"))
                or line.startswith(("GET time-index-table-updates", "PATCH ")) and "execution" not in line], sent
    # The volatility's registered tree is the declared one: its returns and their prices.
    assert sorted(volatility.table_update.get_all_dependencies_update_priority()["update_hash"]) == sorted(
        [returns.update_hash, returns.prices.update_hash])


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_failed_dependency_stops_only_the_updaters_that_need_it(api_runtime, monkeypatch):
    from metatables import TableUpdateRun, UpdatersFailedError, run_updaters

    _, other, volatility = _pipeline()
    monkeypatch.setattr(tutorial, "random", lambda: 0.25)  # DailyReturns fails
    with pytest.raises(UpdatersFailedError, match="rollingvolatility.*blocked") as failure:
        run_updaters([other, volatility])
    outcomes = failure.value.outcomes
    assert [outcome.state for outcome in outcomes] == ["succeeded", "blocked"]
    # The blocked updater carries the error that stopped it.
    assert "Simulated DailyReturns failure" in str(outcomes[1].error) and outcomes[0].error is None
    listed = TableUpdateRun.list_invocations()["results"]
    assert len(listed) == 1 and listed[0]["outcome"] == "failed"
    assert _states(TableUpdateRun.get_invocation_graph(listed[0]["uid"])) == {
        "RecordedPrices": "succeeded", "DailyReturns": "failed",
        "OtherReturns": "succeeded", "RollingVolatility": "blocked"}

    # A run of one updater raises the error that stopped it, as it always has.
    with pytest.raises(RuntimeError, match="Simulated DailyReturns failure"):
        volatility.run()
    alone = TableUpdateRun.list_invocations()["results"][0]
    assert alone["outcome"] == "failed" and alone["head_count"] == 1


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_dependencies_only_run_skips_every_head(api_runtime):
    from metatables import TableUpdateRun, run_updaters

    _, other, volatility = _pipeline()
    outcomes = run_updaters([other, volatility], update_only_tree=True)
    assert [outcome.state for outcome in outcomes] == ["skipped", "skipped"]
    listed = TableUpdateRun.list_invocations()["results"]
    assert len(listed) == 1 and listed[0]["outcome"] == "succeeded"
    assert all(head["state"] == "skipped" and head["run_uid"] is None for head in listed[0]["heads"])
    assert _states(TableUpdateRun.get_invocation_graph(listed[0]["uid"])) == {
        "RecordedPrices": "succeeded", "DailyReturns": "succeeded",
        "OtherReturns": "skipped", "RollingVolatility": "skipped"}
    # Neither head was executed.
    for head in (other, volatility):
        assert TableUpdateRun.filter(table_update_uid=str(head.table_update.uid)) == []


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_the_tutorial_runs_two_outputs_of_the_prices_as_one_invocation(api_runtime, monkeypatch, capsys):
    from metatables import TableUpdateRun, UpdatersFailedError
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial.operations import read_average, read_volatility, seed_assets

    setup_metatables()
    seed_assets()
    monkeypatch.setattr(tutorial, "random", lambda: 0.75)  # DailyReturns succeeds
    assert tutorial.run_pipeline("together") == {
        "root": "together", "completed": True,
        "updaters": {"RollingVolatility": "succeeded", "MovingAverage": "succeeded"}}
    listed = TableUpdateRun.list_invocations()["results"]
    assert len(listed) == 1 and listed[0]["outcome"] == "succeeded"
    assert sorted(head["label"] for head in listed[0]["heads"]) == ["MovingAverage", "RollingVolatility"]
    # A head and an attempt carry the hash that tells two updaters of one class apart.
    hashes = {head["update_hash"] for head in listed[0]["heads"]}
    assert hashes == {updater.update_hash for updater in (tutorial.build_pipeline("volatility"), tutorial.build_pipeline("average"))}
    graph = TableUpdateRun.get_invocation_graph(listed[0]["uid"])
    # Graphs of three and of two updaters are four nodes: the prices are in both.
    assert _states(graph) == {name: "succeeded" for name in (
        "RecordedPrices", "DailyReturns", "RollingVolatility", "MovingAverage")}
    written = {node["output_table_uid"] for node in graph["nodes"] if node["kind"] == "update"}
    assert len(written) == 4  # every updater writes its own table
    assert len(read_volatility("SPY")) == 18 and len(read_average("SPY")) == 19
    prices = next(node for node in graph["nodes"] if node["label"] == "RecordedPrices")
    [attempt] = requests.get(
        f"{api_runtime.url}/table-update-runs/", params={"table_update_uid": prices["uid"]},
        headers={"X-MetaTables-Local-Token": api_runtime.token}, timeout=5).json()["results"]
    assert attempt["updater_label"] == "RecordedPrices" and attempt["update_hash"] == prices["update_hash"]

    capsys.readouterr()
    monkeypatch.setattr(tutorial, "random", lambda: 0.25)  # DailyReturns fails
    with pytest.raises(UpdatersFailedError):
        tutorial.run_pipeline("together")
    # Only the volatility needs the returns: the moving average still ran.
    failed = TableUpdateRun.list_invocations()["results"][0]
    assert failed["outcome"] == "failed"
    assert _states(TableUpdateRun.get_invocation_graph(failed["uid"])) == {
        "RecordedPrices": "succeeded", "DailyReturns": "failed",
        "RollingVolatility": "blocked", "MovingAverage": "succeeded"}
    assert '"RollingVolatility": "blocked"' in capsys.readouterr().out
    assert len(TableUpdateRun.filter(table_update_uid=prices["uid"])) == 2


def _fake(uid, **dependencies):
    """An updater the runner can plan without an API: a uid and its declared dependencies."""
    return SimpleNamespace(
        table_update=SimpleNamespace(uid=uid), update_hash=uid, dependency_kind="table_update",
        hash_namespace="", update_manager=None, logger=SimpleNamespace(
            debug=lambda *a, **k: None, info=lambda *a, **k: None, exception=lambda *a, **k: None),
        dependencies=lambda: dependencies,
    )


def _planned(monkeypatch, heads, failing=(), **options):
    """Plan ``heads`` and run the loop with every start replaced; returns what started."""
    monkeypatch.setattr(runner, "configure_run_logging", lambda: None)
    monkeypatch.setattr(runner.UpdateRunner, "_refresh_dependency_statistics", lambda self, updater, ran: None)
    started = []

    def start(self, node, uid):
        started.append(uid)
        error = uid in failing
        # A node that started asks at its end whether it is the last one that will run.
        node.invocation_uid, node._closed_invocation = "invocation", node._closes(error)
        if error:
            raise RuntimeError(f"{uid} failed")
        return False, f"{uid} result"

    monkeypatch.setattr(runner.UpdateRunner, "_start_node", start)
    closed = []
    monkeypatch.setattr(runner.TableUpdateRun, "close_invocation", classmethod(lambda cls, uid: closed.append(uid)))
    run = runner.UpdateRunner(heads, **options)
    run._prepare_run_graph()
    return run, run._execute_nodes(), started, closed


def test_the_plan_is_the_union_of_the_graphs_and_runs_each_node_once_in_order(monkeypatch):
    prices, calendar_x, calendar_y = _fake("p"), _fake("x"), _fake("y")
    a, b, c = (_fake(uid, prices=prices, calendar=calendar)
               for uid, calendar in (("a", calendar_x), ("b", calendar_x), ("c", calendar_y)))
    # Passing the shared dependency as well changes nothing: it is not a head.
    run, outcomes, started, closed = _planned(monkeypatch, [a, b, c, prices])
    assert run._heads == {"a", "b", "c"}
    assert started == ["p", "x", "y", "a", "b", "c"]
    assert [outcome.state for outcome in outcomes] == ["succeeded"] * 4
    assert outcomes[0].result == "a result" and outcomes[3].updater is prices
    assert sorted(node["update_uid"] for node in run.graph_plan["nodes"]) == ["a", "b", "c", "p", "x", "y"]
    # The last end closed the invocation, so no separate close was sent.
    assert closed == [] and not run._invocation_open


def test_after_a_failure_a_node_runs_only_if_a_head_that_can_still_succeed_needs_it(monkeypatch):
    prices, calendar_x, calendar_y, only_a = _fake("p"), _fake("x"), _fake("y"), _fake("z")
    a = _fake("a", prices=prices, calendar=calendar_x, extra=only_a)
    b = _fake("b", prices=prices, calendar=calendar_y)
    run, outcomes, started, closed = _planned(monkeypatch, [a, b], failing={"p"})
    # The shared dependency failed: both heads are lost and nothing else starts.
    assert started == ["p"] and [outcome.state for outcome in outcomes] == ["blocked", "blocked"]
    assert all(str(outcome.error) == "p failed" for outcome in outcomes) and closed == []

    run, outcomes, started, closed = _planned(monkeypatch, [a, b], failing={"x"})
    # Only a needs x. Its other dependency z no longer runs; b and what b needs still do.
    assert started == ["p", "x", "y", "b"]
    assert [(outcome.state, str(outcome.error)) for outcome in outcomes] == [("blocked", "x failed"), ("succeeded", "None")]
    assert closed == []

    # With one head any failure loses it, so nothing else starts: the run fails fast.
    run, outcomes, started, closed = _planned(monkeypatch, [a], failing={"p"})
    assert started == ["p"] and outcomes[0].state == "blocked"


def test_a_run_that_stops_with_nodes_left_closes_its_invocation(monkeypatch):
    prices = _fake("p")
    a, b = _fake("a", prices=prices), _fake("b", prices=prices)
    monkeypatch.setattr(runner, "configure_run_logging", lambda: None)
    monkeypatch.setattr(runner.UpdateRunner, "_refresh_dependency_statistics", lambda self, updater, ran: None)
    closed = []
    monkeypatch.setattr(runner.TableUpdateRun, "close_invocation", classmethod(lambda cls, uid: closed.append(uid)))

    def start(self, node, uid):
        if uid == "b":
            # Held by another process past the wait: it never started, so no end closed.
            raise runner.UpdateHeldError("b was still being updated")
        node.invocation_uid, node._closed_invocation = "invocation", node._closes(False)
        return False, None

    monkeypatch.setattr(runner.UpdateRunner, "_start_node", start)
    run = runner.UpdateRunner([a, b])
    run._prepare_run_graph()
    outcomes = run._execute_nodes()
    assert [outcome.state for outcome in outcomes] == ["succeeded", "failed"]
    assert closed == ["invocation"]


def test_options_apply_to_the_whole_run(monkeypatch):
    prices = _fake("p")
    a, b = _fake("a", prices=prices), _fake("b", prices=prices)
    run, outcomes, started, closed = _planned(monkeypatch, [a, b], update_only_tree=True)
    assert started == ["p"] and [outcome.state for outcome in outcomes] == ["skipped", "skipped"]
    # With dependencies disabled only the updaters passed are nodes.
    run, outcomes, started, closed = _planned(monkeypatch, [a, b], update_tree=False)
    assert started == ["a", "b"] and run.graph_plan["nodes"][0]["upstream_update_uids"] == ["p"]
    with pytest.raises(ValueError, match="one updater"):
        runner.UpdateRunner([a, b], override_update_stats=object())
    with pytest.raises(ValueError, match="At least one"):
        runner.UpdateRunner([])
