"""Every node of a graph runs in its own run of the node Job (ADR 0032).

The client and the API are real. The platform is not: a stand-in node Job executes the
node entry point in this process, so a Job run here ends before ``run_job`` returns.
Nothing in this module shows two containers running at the same time.

A node Job run is a new process. The stand-in starts each node with no table class
bound to its registration, as a new process has them.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests
from pydantic import BaseModel, ConfigDict
from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase, mapped_column

from metatables import (
    NodeResources,
    PlatformTimeIndexMetaTable,
    TimeIndexTableRef,
    TimeIndexTableUpdater,
)
from metatables.examples.tutorial import updaters as tutorial
from metatables.updaters import job_mode
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime  # noqa: F401

NODE_JOB = "Updater node"
_BINDINGS = ("__metatable__", "__metatable_uid__", "__metatable_data_source_uid__",
             "__metatable_physical_schema__", "__metatable_physical_table_name__", "__time_index_meta_table__")


def _table_classes(base=PlatformTimeIndexMetaTable):
    for model in base.__subclasses__():
        yield model
        yield from _table_classes(model)


@contextmanager
def _as_a_new_process():
    """Run with no table class bound to its registration, then put the bindings back."""
    bound = [(model, name, vars(model)[name]) for model in _table_classes() for name in _BINDINGS if name in vars(model)]
    for model, name, _ in bound:
        setattr(model, name, None)
    try:
        yield
    finally:
        for model, name, value in bound:
            setattr(model, name, value)


def _built_table(model, name):
    """A class of ``model``'s registered table that a function returns: no module holds it."""
    class Base(DeclarativeBase):
        metadata = MetaData()

    columns = {column.name: mapped_column(column.type, nullable=column.nullable) for column in model.__table__.columns}
    return type(name, (PlatformTimeIndexMetaTable, Base), {
        "__tablename__": model.__tablename__, "__metatable_namespace__": model.__metatable_namespace__,
        "__metatable_identifier__": model.__metatable_identifier__, "__time_index_name__": "time_index",
        "__index_names__": ["time_index", "symbol"], "__cadence__": "1d", **columns})


class SizedAverage(tutorial.MovingAverage):
    def node_resources(self):
        return NodeResources(cpu_request="16", memory_request="64")


class DatedPrices(tutorial.RecordedPrices):
    """Takes a date outside its pydantic config, where it is saved as text."""

    def __init__(self, config, output_table, *, as_of: date, hash_namespace=None):
        self.as_of = as_of
        super().__init__(config=config, output_table=output_table, hash_namespace=hash_namespace)


class AverageOf(TimeIndexTableUpdater):
    """Takes the updater it reads as a constructor argument, not from inside the class."""

    def __init__(self, config, output_table, *, prices, hash_namespace=None):
        self.prices = prices
        super().__init__(config=config, output_table=output_table, hash_namespace=hash_namespace)

    def dependencies(self):
        return {"prices": self.prices}

    def update(self):
        prices = self.prices.get_df_between_dates(
            start_date=self.config.offset_start, dimension_filters={"symbol": list(self.config.symbols)})
        return tutorial.moving_average(
            prices, window_sessions=self.config.window_sessions,
            after=tutorial.own_progress(self.update_statistics, self.config.symbols))


class Source(BaseModel):
    """A pydantic model that holds what an updater reads, in a typed field."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    reads: TimeIndexTableUpdater | TimeIndexTableRef


class DirectConfig(tutorial.AverageConfig):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    reads: TimeIndexTableUpdater | TimeIndexTableRef


class NestedConfig(tutorial.AverageConfig):
    source: Source


class AverageOfHeld(TimeIndexTableUpdater):
    """Reads the updater or the table reference its config holds."""

    def _held(self):
        return self.config.reads if isinstance(self.config, DirectConfig) else self.config.source.reads

    def dependencies(self):
        return {"reads": self._held()}

    def update(self):
        prices = self._held().get_df_between_dates(
            start_date=self.config.offset_start, dimension_filters={"symbol": list(self.config.symbols)})
        return tutorial.moving_average(
            prices, window_sessions=self.config.window_sessions,
            after=tutorial.own_progress(self.update_statistics, self.config.symbols))


class BadRequestError(Exception):
    """Stands for the SDK's error when the platform refuses a run's size."""

    payload = {"memory_request": ["Memory must be from 1 to 6.5 times the CPU."]}


class PermissionDeniedError(Exception):
    """Stands for the SDK's error when the caller lacks the Job's `run_sized` action."""


@pytest.fixture
def platform(monkeypatch):
    """A node Job whose runs execute the node entry point here and have ended when read."""
    state = SimpleNamespace(runs=[], behavior="run", refuse_sized=None)

    class NodeJob:
        workload_user_uid = str(uuid4())

        def run_job(self, *, timeout=None, command_args=None, **compute):
            if compute and state.refuse_sized:
                raise state.refuse_sized("refused")
            run = SimpleNamespace(args=command_args, compute=compute, uid=str(uuid4()))
            state.runs.append(run)
            if state.behavior == "run":
                try:
                    with _as_a_new_process():
                        job_mode.run_updater_node(command_args)
                except SystemExit:
                    pass
            elif state.behavior == "die_running":
                # The container starts its node and is killed before the node ends.
                from metatables import TimeIndexTableUpdate

                named = dict(zip(command_args[::2], command_args[1::2], strict=True))
                TimeIndexTableUpdate.get(uid=named["--update-uid"]).set_start_of_execution(
                    execution_uid=named["--execution-uid"], invocation_uid=named["--invocation-uid"],
                    admission_uid=str(uuid4()))
            return {"message": "started", "job_run_uid": run.uid}

    monkeypatch.setattr(job_mode, "_hosted_runtime", lambda: True)
    monkeypatch.setattr(job_mode, "_find_node_job", lambda name: NodeJob())
    monkeypatch.setattr(job_mode, "_job_run_active", lambda job_run_uid: False)
    monkeypatch.setattr(job_mode, "POLL_SECONDS", 0)
    monkeypatch.setattr(job_mode, "LIVENESS_SECONDS", 0)
    return state


def _tutorial(monkeypatch, *, returns_fail=False):
    from metatables.examples.scripts.setup_metatables import setup_metatables
    from metatables.examples.tutorial.operations import seed_assets

    setup_metatables()
    seed_assets()
    monkeypatch.setattr(tutorial, "random", lambda: 0.25 if returns_fail else 0.75)
    return tutorial.build_pipeline("volatility"), tutorial.build_pipeline("average")


def _tables(platform):
    return [run.args[run.args.index("--output-table") + 1].rsplit(":", 1)[-1] for run in platform.runs]


def _states(graph):
    return {node["label"]: node["state"] for node in graph["nodes"] if node["kind"] == "update"}


def _invocations():
    from metatables import TableUpdateRun

    return TableUpdateRun.list_invocations()["results"]


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_every_node_of_a_joined_graph_runs_in_its_own_job_run(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun, run_updaters
    from metatables.examples.tutorial.jobs import update_together

    volatility, average = _tutorial(monkeypatch)
    sent, rewritten = [], []
    send = requests.Session.request

    def record(session, method, url, *args, **kwargs):
        if url.startswith(api_runtime.url):
            sent.append(f"{method} {urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]}")
            if method == "PATCH" and "build_configuration" in (kwargs.get("json") or {}):
                rewritten.append(url)
        return send(session, method, url, *args, **kwargs)

    # The tutorial's own parallel run: its orchestrator script makes this call.
    assert update_together.NODE_JOB == NODE_JOB
    with monkeypatch.context() as recording:
        recording.setattr(requests.Session, "request", record)
        assert tutorial.run_together(node_job=NODE_JOB) == {
            "root": "together", "completed": True,
            "updaters": {"RollingVolatility": "succeeded", "MovingAverage": "succeeded"}}
    # One request opens the invocation and one closes it; each node sends its own start
    # and end, and no saved configuration had to be rewritten.
    assert sent.count("POST update-invocations") == sent.count("PATCH close") == 1
    assert sent.count("PATCH set-start-of-execution") == sent.count("PATCH set-end-of-execution") == 4
    assert rewritten == []
    listed = _invocations()
    assert len(listed) == 1 and listed[0]["outcome"] == "succeeded" and listed[0]["node_count"] == 4
    graph = TableUpdateRun.get_invocation_graph(listed[0]["uid"])
    assert _states(graph) == {name: "succeeded" for name in (
        "RecordedPrices", "DailyReturns", "MovingAverage", "RollingVolatility")}
    # One Job run per node, heads included, each started with its own table class. The
    # prices run first, and the volatility only after the returns it reads.
    tables = _tables(platform)
    assert tables[0] == "DailyClose" and tables[-1] == "RollingVolatility"
    assert sorted(tables[1:3]) == ["DailyReturn", "MovingAverage"]
    assert all(run.compute == {} for run in platform.runs)
    assert all(run.args[run.args.index("--invocation-uid") + 1] == listed[0]["uid"] for run in platform.runs)
    assert len({node["run_uid"] for node in graph["nodes"] if node["kind"] == "update"}) == 4
    # The same graph in-process afterwards is unchanged, and a Job-mode outcome has no
    # frame: it stays in its Job run.
    assert [outcome.state for outcome in run_updaters([volatility, average])] == ["succeeded", "succeeded"]
    assert len(_invocations()) == 2 and len(platform.runs) == 4
    outcomes = run_updaters([volatility, average], node_job=NODE_JOB)
    assert [(outcome.state, outcome.result, outcome.error) for outcome in outcomes] == [("succeeded", None, None)] * 2


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_failed_node_stops_only_the_heads_that_need_it(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun, UpdatersFailedError, run_updaters

    volatility, average = _tutorial(monkeypatch, returns_fail=True)
    with pytest.raises(UpdatersFailedError) as failure:
        run_updaters([volatility, average], node_job=NODE_JOB, max_parallel_nodes=1)
    assert [outcome.state for outcome in failure.value.outcomes] == ["blocked", "succeeded"]
    assert "DailyReturns" in str(failure.value.outcomes[0].error)
    listed = _invocations()
    assert len(listed) == 1 and listed[0]["outcome"] == "failed"
    assert _states(TableUpdateRun.get_invocation_graph(listed[0]["uid"])) == {
        "RecordedPrices": "succeeded", "DailyReturns": "failed",
        "MovingAverage": "succeeded", "RollingVolatility": "blocked"}
    # The blocked head never got a Job run.
    assert sorted(_tables(platform)) == ["DailyClose", "DailyReturn", "MovingAverage"]


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_node_declares_the_size_of_its_own_job_run(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun
    from metatables.examples.tutorial.tables import DailyClose
    from metatables.examples.tutorial.tables import MovingAverage as AverageTable

    _tutorial(monkeypatch)
    sized = SizedAverage(config=tutorial.AverageConfig(price_table=DailyClose), output_table=AverageTable,
                         hash_namespace="market-tutorial")
    assert sized.run(node_job=NODE_JOB) == (False, None)
    assert [(table, run.compute) for table, run in zip(_tables(platform), platform.runs, strict=True)] == [
        ("DailyClose", {}), ("MovingAverage", {"cpu_request": "16", "memory_request": "64"})]

    # A size the platform refuses starts no Job run: that node fails and the run ends.
    platform.runs.clear()
    platform.refuse_sized = BadRequestError
    with pytest.raises(job_mode.NodeJobRunError, match="started no run.*memory_request"):
        sized.run(node_job=NODE_JOB)
    assert _tables(platform) == ["DailyClose"]
    # An orchestrator that holds only `runner` is told which policy to declare.
    platform.refuse_sized = PermissionDeniedError
    with pytest.raises(job_mode.NodeJobRunError, match="policy: sized_runner.*workflow file"):
        sized.run(node_job=NODE_JOB)
    newest = _invocations()[0]
    assert newest["outcome"] == "failed"
    assert _states(TableUpdateRun.get_invocation_graph(newest["uid"])) == {
        "RecordedPrices": "succeeded", "SizedAverage": "not_run"}


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_job_run_that_ends_without_its_node_fails_the_node(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun

    _, average = _tutorial(monkeypatch)
    platform.behavior = "die_before_start"
    with pytest.raises(job_mode.NodeJobRunError, match="ended before the node reported its end"):
        average.run(node_job=NODE_JOB)
    newest = _invocations()[0]
    assert newest["outcome"] == "failed" and len(platform.runs) == 1
    assert _states(TableUpdateRun.get_invocation_graph(newest["uid"])) == {
        "RecordedPrices": "not_run", "MovingAverage": "not_run"}

    # Killed during the calculation: the orchestrator ends the node's execution as failed.
    platform.behavior = "die_running"
    with pytest.raises(job_mode.NodeJobRunError, match="ended before the node reported its end"):
        average.run(node_job=NODE_JOB)
    newest = _invocations()[0]
    assert newest["outcome"] == "failed"
    assert _states(TableUpdateRun.get_invocation_graph(newest["uid"])) == {
        "RecordedPrices": "failed", "MovingAverage": "blocked"}
    # The update is free again: the next run is not held by an unfinished execution.
    platform.behavior = "run"
    assert average.run(node_job=NODE_JOB) == (False, None)


def _stopped_while_a_node_runs(monkeypatch, platform, own_status, own_job_run=True):
    """An orchestrator the platform stops while its first node runs in a live Job run."""
    platform.behavior = "die_running"
    seen = SimpleNamespace(own=str(uuid4()), own_reads=[], aborted=[], refuse_abort=None)
    if own_job_run:
        monkeypatch.setenv("JOB_RUN_UID", seen.own)
    else:
        monkeypatch.delenv("JOB_RUN_UID", raising=False)

    def the_signal_arrives(job_run_uid):
        raise SystemExit(143)

    def own_status_read(job_run_uid, timeout=None):
        seen.own_reads.append(job_run_uid)
        return own_status

    def abort(job_run_uid):
        if seen.refuse_abort:
            raise seen.refuse_abort
        seen.aborted.append(job_run_uid)

    monkeypatch.setattr(job_mode, "_job_run_active", the_signal_arrives)
    monkeypatch.setattr(job_mode, "_job_run_status", own_status_read)
    monkeypatch.setattr(job_mode, "_abort_job_run", abort)
    monkeypatch.setattr(job_mode, "OWN_STATUS_READ_SECONDS", 0)
    return seen


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_cancelled_orchestrator_stops_its_node_job_runs_and_the_run_ends_together(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun

    _, average = _tutorial(monkeypatch)
    seen = _stopped_while_a_node_runs(monkeypatch, platform, own_status="ABORTED")
    with pytest.raises(SystemExit) as stop:
        average.run(node_job=NODE_JOB)
    assert stop.value.code == 143
    # A person cancelled this Job run: the node Job run it started is stopped too.
    assert seen.own_reads == [seen.own] and seen.aborted == [platform.runs[0].uid]
    # Its node is ended, so the invocation closes and nothing is left unfinished.
    newest = _invocations()[0]
    assert newest["outcome"] == "failed"
    graph = TableUpdateRun.get_invocation_graph(newest["uid"])
    assert _states(graph) == {"RecordedPrices": "failed", "MovingAverage": "blocked"}
    assert {node["label"]: node.get("reason") for node in graph["nodes"] if node["kind"] == "update"} == {
        "RecordedPrices": "process_stopped", "MovingAverage": "dependency_failed"}
    # The update is free: the next run starts at once.
    platform.behavior = "run"
    monkeypatch.setattr(job_mode, "_job_run_active", lambda job_run_uid: False)
    assert average.run(node_job=NODE_JOB) == (False, None)


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
@pytest.mark.parametrize("own_status, own_job_run, reads", [("RUNNING", True, 3), ("ABORTED", False, 0)],
                         ids=["not-a-cancel", "no-own-job-run"])
def test_an_orchestrator_stopped_for_another_reason_leaves_its_nodes_running(
        api_runtime, monkeypatch, platform, own_status, own_job_run, reads):
    """A maximum runtime or an eviction is not a cancel: the started nodes finish (ADR 0032, section 8)."""
    from metatables import TableUpdateRun

    _, average = _tutorial(monkeypatch)
    seen = _stopped_while_a_node_runs(monkeypatch, platform, own_status, own_job_run)
    with pytest.raises(SystemExit):
        average.run(node_job=NODE_JOB)
    # The cancel is recorded just after the stop is asked for, so the status is read more than once.
    assert len(seen.own_reads) == reads and not seen.aborted
    newest = _invocations()[0]
    assert newest["outcome"] == "unfinished"
    assert _states(TableUpdateRun.get_invocation_graph(newest["uid"]))["RecordedPrices"] == "running"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_node_job_run_that_cannot_be_stopped_keeps_its_node(api_runtime, monkeypatch, platform):
    from metatables import TableUpdateRun

    _, average = _tutorial(monkeypatch)
    seen = _stopped_while_a_node_runs(monkeypatch, platform, own_status="ABORTED")
    seen.refuse_abort = PermissionDeniedError("missing_action jobs.abort")
    with pytest.raises(SystemExit):
        average.run(node_job=NODE_JOB)
    # A node whose Job run still runs is not ended, and the invocation stays open for it.
    newest = _invocations()[0]
    assert newest["outcome"] == "unfinished"
    assert _states(TableUpdateRun.get_invocation_graph(newest["uid"]))["RecordedPrices"] == "running"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_run_that_cannot_execute_in_job_runs_is_refused_before_anything_starts(api_runtime, monkeypatch, platform):
    from metatables.examples.tutorial.tables import DailyClose

    _, average = _tutorial(monkeypatch)
    with pytest.raises(job_mode.JobModeError, match="override_update_stats"):
        average.run(node_job=NODE_JOB, override_update_stats=object())
    with pytest.raises(ValueError, match="max_parallel_nodes"):
        average.run(node_job=NODE_JOB, max_parallel_nodes=0)
    # A date outside the pydantic config is saved as text: the node would get a string.
    dated = DatedPrices(config=tutorial.PriceConfig(), output_table=DailyClose, as_of=date(2026, 6, 15),
                        hash_namespace="market-tutorial")
    with pytest.raises(job_mode.NodeRebuildError, match="DatedPrices.*'as_of'"):
        dated.run(node_job=NODE_JOB)
    # A local runtime has no Jobs that could reach it.
    monkeypatch.setattr(job_mode, "_hosted_runtime", lambda: False)
    with pytest.raises(job_mode.JobModeError, match="hosted runtime"):
        average.run(node_job=NODE_JOB)
    assert _invocations() == [] and platform.runs == []


def test_the_node_job_is_found_by_name_and_must_be_the_only_one(monkeypatch):
    from mainsequence.client.models_helpers import Job

    found = []
    monkeypatch.setattr(Job, "filter", classmethod(lambda cls, **filters: found))
    with pytest.raises(job_mode.JobModeError, match="0 Jobs named 'Updater node'"):
        job_mode._find_node_job(NODE_JOB)
    found.append(SimpleNamespace(image_status="building", workload_user_uid=str(uuid4())))
    with pytest.raises(job_mode.JobModeError, match="not ready"):
        job_mode._find_node_job(NODE_JOB)
    found[0].image_status = "ready"
    assert job_mode._find_node_job(NODE_JOB) is found[0]
    found.append(found[0])
    with pytest.raises(job_mode.JobModeError, match="2 Jobs named"):
        job_mode._find_node_job(NODE_JOB)


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_an_updater_passed_as_a_constructor_argument_is_rebuilt_in_the_node(api_runtime, monkeypatch, platform):
    from metatables.examples.tutorial.tables import DailyClose
    from metatables.examples.tutorial.tables import MovingAverage as AverageTable

    _tutorial(monkeypatch)
    prices = tutorial.RecordedPrices(config=tutorial.PriceConfig(), output_table=DailyClose,
                                     hash_namespace="market-tutorial")
    average = AverageOf(config=tutorial.AverageConfig(price_table=DailyClose), output_table=AverageTable,
                        prices=prices, hash_namespace="market-tutorial")
    assert average.run(node_job=NODE_JOB) == (False, None)
    # The node gets the table class of the updater it takes, which no saved configuration holds.
    passed = platform.runs[-1].args
    assert passed[passed.index("--argument-table") + 1] == (
        f"{prices.output_table_uid}=metatables.examples.tutorial.tables:DailyClose")
    assert "--argument-table" not in platform.runs[0].args
    assert _invocations()[0]["outcome"] == "succeeded"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_table_class_a_function_returns_is_refused_before_anything_starts(api_runtime, monkeypatch, platform):
    from metatables.examples.tutorial.tables import DailyClose
    from metatables.examples.tutorial.tables import MovingAverage as AverageTable

    _tutorial(monkeypatch)
    price_storage = _built_table(DailyClose, "PriceStorage_3f9a1c")
    average_storage = _built_table(AverageTable, "AverageStorage_3f9a1c")
    refusal = "Table class {}_3f9a1c cannot be imported as .*Declare it with a class statement"
    # As the node's own output table.
    own = tutorial.MovingAverage(config=tutorial.AverageConfig(price_table=DailyClose),
                                 output_table=average_storage, hash_namespace="built-tables")
    with pytest.raises(job_mode.NodeRebuildError, match=refusal.format("AverageStorage")):
        own.run(node_job=NODE_JOB)
    # Held in a config: the dependency inside the class writes it, so its node is refused.
    held = tutorial.MovingAverage(config=tutorial.AverageConfig(price_table=price_storage),
                                  output_table=AverageTable, hash_namespace="built-tables")
    with pytest.raises(job_mode.NodeRebuildError, match=refusal.format("PriceStorage")):
        held.run(node_job=NODE_JOB)
    with pytest.raises(job_mode.NodeRebuildError, match=refusal.format("PriceStorage")):
        job_mode.node_arguments(held)
    # As the table of an updater passed as a constructor argument.
    prices = tutorial.RecordedPrices(config=tutorial.PriceConfig(), output_table=price_storage,
                                     hash_namespace="built-tables")
    passed = AverageOf(config=tutorial.AverageConfig(price_table=DailyClose), output_table=AverageTable,
                       prices=prices, hash_namespace="built-tables")
    with pytest.raises(job_mode.NodeRebuildError, match=refusal.format("PriceStorage")):
        job_mode.node_arguments(passed)
    assert _invocations() == [] and platform.runs == []
    # In one process the same updaters run: the rule is about a node finding the class.
    failed, _ = own.run()
    assert failed is False


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_a_node_binds_the_table_class_it_imports_and_checks_it_is_the_updates_table(api_runtime, monkeypatch, platform):
    from metatables.examples.tutorial.tables import MovingAverage as AverageTable

    _, average = _tutorial(monkeypatch)
    average.run()
    update_uid, table_uid = str(average.table_update.uid), average.output_table_uid
    with _as_a_new_process():
        # Nothing has bound the class in a new process; the node binds it before checking it.
        assert AverageTable.get_time_index_meta_table() is None
        rebuilt = job_mode.rebuild_updater(update_uid, "metatables.examples.tutorial.tables:MovingAverage")
        assert rebuilt.output_table is AverageTable and rebuilt.output_table_uid == table_uid
        assert rebuilt.update_hash == average.update_hash
        with pytest.raises(job_mode.NodeRebuildError, match="DailyClose is not the class of table"):
            job_mode.rebuild_updater(update_uid, "metatables.examples.tutorial.tables:DailyClose")


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_an_updater_or_a_reference_in_a_typed_config_field_runs_in_a_node(api_runtime, monkeypatch, platform):
    from metatables.examples.tutorial.tables import DailyClose
    from metatables.examples.tutorial.tables import MovingAverage as AverageTable

    _tutorial(monkeypatch)
    prices = tutorial.RecordedPrices(config=tutorial.PriceConfig(), output_table=DailyClose,
                                     hash_namespace="held")
    prices.run()
    reference = TimeIndexTableRef.from_uid(prices.output_table_uid)
    price_path = "metatables.examples.tutorial.tables:DailyClose"
    for held in (prices, reference):
        for config in (DirectConfig(price_table=DailyClose, reads=held),
                       NestedConfig(price_table=DailyClose, source=Source(reads=held))):
            average = AverageOfHeld(config=config, output_table=AverageTable, hash_namespace="held")
            # The check rebuilds the model with the live value, which its field type accepts.
            arguments = job_mode.node_arguments(average)
            # An updater a model holds is found there, and the class of its table is sent.
            assert arguments["argument_tables"] == ({prices.output_table_uid: price_path} if held is prices else {})
            assert average.run(node_job=NODE_JOB) == (False, None)
            assert _invocations()[0]["outcome"] == "succeeded"
            with _as_a_new_process():
                rebuilt = job_mode.rebuild_updater(
                    str(average.table_update.uid), arguments["output_table"], arguments["argument_tables"])
                assert rebuilt.update_hash == average.update_hash and type(rebuilt._held()) is type(held)
    # A saved form that names what no live argument holds is refused, not built.
    with pytest.raises(job_mode.NodeRebuildError, match="names table_update nowhere, which no live argument holds"):
        job_mode._NodeRebuilder(build=False).rebuild({"kind": "table_update", "update_hash": "nowhere"})


def test_the_saved_configuration_follows_the_live_one():
    """An update keeps its first configuration; a field outside the hash can differ since."""
    patched = []
    table_update = SimpleNamespace(build_configuration={"config": {"comment": "first"}},
                                   patch=lambda **changes: patched.append(changes))
    updater = SimpleNamespace(table_update=table_update, local_initial_configuration={"config": {"comment": "now"}})
    job_mode._synchronize_saved_configuration(updater)
    assert patched == [{"build_configuration": {"config": {"comment": "now"}}}]
    assert table_update.build_configuration == {"config": {"comment": "now"}}
    job_mode._synchronize_saved_configuration(updater)
    assert len(patched) == 1
