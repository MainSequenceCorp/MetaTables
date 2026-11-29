"""A run the platform stops reports its end before it exits (MetaTables #175)."""

from __future__ import annotations

import signal
import threading

import pytest

from metatables.examples.tutorial import updaters as tutorial
from metatables.updaters import runner
from metatables.updaters.stop_signal import report_end_when_stopped
from tests.e2e.test_run_updaters import _pipeline, _states
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime  # noqa: F401


@pytest.fixture
def sigterm():
    """Put the process's SIGTERM handler back whatever a test leaves."""
    previous = signal.getsignal(signal.SIGTERM)
    yield previous
    signal.signal(signal.SIGTERM, previous)


def test_sigterm_during_a_run_raises_system_exit_and_the_handler_is_put_back(sigterm):
    with pytest.raises(SystemExit) as stop, report_end_when_stopped() as stopped:
        assert signal.getsignal(signal.SIGTERM) is not sigterm and not stopped
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            # A second signal does not interrupt the end the first one is reporting.
            signal.raise_signal(signal.SIGTERM)
    assert stop.value.code == 128 + signal.SIGTERM and stopped == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is sigterm


def test_an_applications_own_handler_is_put_back_and_then_called(sigterm):
    seen = []

    def own(signum, frame):
        seen.append(signum)

    signal.signal(signal.SIGTERM, own)
    with pytest.raises(SystemExit), report_end_when_stopped():
        signal.raise_signal(signal.SIGTERM)
        raise AssertionError("the stop did not interrupt the run")
    assert signal.getsignal(signal.SIGTERM) is own and seen == [signal.SIGTERM]

    # A run that was not stopped leaves the application's handler uncalled.
    with report_end_when_stopped() as stopped:
        pass
    assert not stopped and seen == [signal.SIGTERM]


def test_a_run_changes_nothing_when_it_cannot_or_must_not_handle_the_signal(sigterm):
    # An application that ignores SIGTERM keeps ignoring it.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with report_end_when_stopped() as stopped:
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
        signal.raise_signal(signal.SIGTERM)
    assert not stopped
    signal.signal(signal.SIGTERM, sigterm)

    # A run inside a run keeps the outer run's handler, and leaves it installed.
    with report_end_when_stopped():
        outer = signal.getsignal(signal.SIGTERM)
        with report_end_when_stopped():
            assert signal.getsignal(signal.SIGTERM) is outer
        assert signal.getsignal(signal.SIGTERM) is outer
    assert signal.getsignal(signal.SIGTERM) is sigterm

    # Python delivers no signal to another thread and refuses a handler from one.
    failures = []

    def in_thread():
        try:
            with report_end_when_stopped():
                assert signal.getsignal(signal.SIGTERM) is sigterm
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    thread = threading.Thread(target=in_thread)
    thread.start()
    thread.join()
    assert not failures


def test_a_stop_is_not_a_node_failure_and_no_further_node_starts(monkeypatch, sigterm):
    from tests.e2e.test_run_updaters import _fake

    a, b = _fake("a"), _fake("b")
    monkeypatch.setattr(runner, "configure_run_logging", lambda: None)
    monkeypatch.setattr(runner.UpdateRunner, "_refresh_dependency_statistics", lambda self, updater, ran: None)
    started = []

    def start(self, node, uid):
        started.append(uid)
        signal.raise_signal(signal.SIGTERM)
        raise AssertionError("the stop did not interrupt the node")

    monkeypatch.setattr(runner.UpdateRunner, "_start_node", start)
    run = runner.UpdateRunner([a, b])
    run._prepare_run_graph()
    # The loop takes an Exception for a node's failure and goes on; a stop is not one.
    with pytest.raises(SystemExit), report_end_when_stopped():
        run._execute_nodes()
    assert len(started) == 1


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_stopped_run_ends_its_update_as_failed_and_frees_it(api_runtime, monkeypatch, sigterm):
    from metatables import TableUpdateRun, run_updaters

    _, other, volatility = _pipeline()
    returns = volatility.returns

    def stop_during_the_calculation():
        signal.raise_signal(signal.SIGTERM)
        raise AssertionError("the stop did not interrupt the calculation")

    with monkeypatch.context() as stopping:
        stopping.setattr(tutorial, "random", stop_during_the_calculation)  # in DailyReturns.update
        with pytest.raises(SystemExit) as stop:
            run_updaters([other, volatility])
    assert stop.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) is sigterm

    # The run reported its end: the node is failed, not unfinished, and the invocation is closed.
    listed = TableUpdateRun.list_invocations()["results"]
    assert len(listed) == 1 and listed[0]["outcome"] == "failed"
    states = _states(TableUpdateRun.get_invocation_graph(listed[0]["uid"]))
    assert states["RecordedPrices"] == "succeeded" and states["DailyReturns"] == "failed"
    assert states["RollingVolatility"] == "blocked"
    assert "running" not in states.values() and "pending" not in states.values()
    attempts = TableUpdateRun.filter(table_update_uid=str(returns.table_update.uid))
    assert len(attempts) == 1 and attempts[0].update_time_end is not None and attempts[0].error_on_update

    # Nothing holds the update: the next run starts at once instead of waiting for the stopped one.
    monkeypatch.setattr(runner, "DEPENDENCY_WAIT_SECONDS", 0)
    assert [outcome.state for outcome in run_updaters([other, volatility])] == ["succeeded", "succeeded"]
