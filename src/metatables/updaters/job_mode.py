"""Run every node of a graph in its own run of one Main Sequence Job (ADR 0032).

The process that calls ``run(node_job=...)`` is the orchestrator: it builds the plan
from code, opens the invocation and starts one run of the node Job per ready node. A
node Job run is ``run_updater_node()``: it rebuilds one updater from its saved
configuration and executes it as a node of that invocation.

A node runs the classes of its own environment: it imports the updater class and
every table class by path. A class a function returns has no import address, so a table
class is declared with a ``class`` statement at the top level of a module (issue #165).

The two never talk to each other. A node reports its start and its end to the API, and
the orchestrator reads the invocation's graph. The Job run's state answers one question
only: is the container still alive? An orchestrator that a person cancels stops the
node Job runs it started, so the run ends together.
"""

from __future__ import annotations

import argparse
import contextvars
import importlib
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel

from metatables.models.sqlalchemy_contracts import PlatformTimeIndexMetaTable
from metatables.models.updates import TableUpdateRun, TimeIndexTableUpdate
from metatables.updaters.configuration import ConfigRebuilder
from metatables.updaters.managers import ensure_registered_output_table
from metatables.updaters.namespacing import disable_hash_namespace, hash_namespace
from metatables.updaters.run_logging import platform_job_reference
from metatables.updaters.time_index_table_refs import TimeIndexTableRef

if TYPE_CHECKING:
    from .runner import UpdaterOutcome, UpdateRunner
    from .updaters import TimeIndexTableUpdater

# Seconds between two reads of the invocation's graph while nodes run.
POLL_SECONDS = 5.0
# Seconds between two reads of one node's Job run. The graph says how a node ended; its
# Job run is read only to notice a container that died without reporting.
LIVENESS_SECONDS = 30.0
REQUEST_TIMEOUT = 60
ACTIVE_JOB_RUN_STATUSES = frozenset({"PENDING", "QUEUED", "RUNNING"})
# A cancelled orchestrator stops its node Job runs (ADR 0032, section 8). The platform
# kills the process 30 seconds after the signal, so every request of the stop is short
# and the node Job runs are stopped at the same time.
STOP_REQUEST_TIMEOUT = 8
STOP_WORKERS = 16
# The platform records a cancel right after it asks the cluster to stop the run, so the
# signal can reach the process first: the run reads its own status this many times.
OWN_STATUS_READS = 3
OWN_STATUS_READ_SECONDS = 1.0
SUCCESS = frozenset({"succeeded", "skipped"})
# Keys of a saved configuration that are not constructor arguments.
_NOT_ARGUMENTS = frozenset({"table_updater_class_import_path", "configuration_schema_version", "hash_namespace"})


class JobModeError(Exception):
    """A run cannot execute its nodes in Job runs; nothing was started."""


class NodeRebuildError(JobModeError):
    """An updater cannot be rebuilt from its saved configuration in another process."""


class NodeJobRunError(Exception):
    """A node did not succeed in its Job run."""


@dataclass(frozen=True)
class NodeResources:
    """The size of one node's Job run. A field left out takes the node Job's own value.

    Values are the platform's: ``cpu_request`` in vCPU, ``memory_request`` in GiB, as
    plain decimal numbers, and ``gpu_request`` GPUs of ``gpu_type``. The platform checks
    them when the run is started; nothing is checked here.
    """

    cpu_request: str | int | float | None = None
    memory_request: str | int | float | None = None
    gpu_request: str | int | None = None
    gpu_type: str | None = None

    def as_run_arguments(self) -> dict[str, Any]:
        return {name: value for name, value in asdict(self).items() if value is not None}


# --- Rebuilding an updater from its saved configuration ---------------------------------


def _import_path(path: str) -> Any:
    """Import ``module:qualname``."""
    module_name, _, qualname = path.partition(":")
    value: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        value = getattr(value, part)
    return value


def _import_address(value: type) -> str | None:
    """``module:qualname`` of a class another process can import by it; None for any other."""
    path = f"{value.__module__}:{value.__qualname__}"
    try:
        found = None if value.__module__ == "__main__" else _import_path(path)
    except (ImportError, AttributeError):
        found = None
    return path if found is value else None


def _importable_path(value: type, what: str) -> str:
    """``module:qualname`` of a class another process can import; refuse any other."""
    path = _import_address(value)
    if path is None:
        raise NodeRebuildError(
            f"{what} {value.__qualname__} cannot be imported as {value.__module__}:{value.__qualname__} "
            "by a node Job run. Declare it with a class statement at the top level of a module of the "
            "repository: a class a function returns, or one defined in the script that is run, has no "
            "import address."
        )
    return path


def _is_table_class(value: Any) -> bool:
    return isinstance(value, type) and issubclass(value, PlatformTimeIndexMetaTable)


def _table_class(table_uid: str, path: str) -> type[PlatformTimeIndexMetaTable]:
    """The class at ``path``, bound to its registration, which must be this table.

    A node Job run is a new process: no table class is bound to its registration yet.
    A class is bound when an updater is constructed with it, so it is bound here before
    it is checked.
    """
    found = _import_path(path)
    ensure_registered_output_table(found, context="A node Job run")
    if found.get_meta_table_uid() != table_uid:
        raise NodeRebuildError(f"{path} is not the class of table {table_uid}.")
    return found


def _live_values(value: Any, found: dict[tuple[str, str], Any]) -> dict[tuple[str, str], Any]:
    """What a saved form names by identity, as the live constructor arguments hold it.

    Keyed by kind and identity: an updater by its update hash, a table reference and a
    registered table class by their table uid.
    """
    from .updaters import TimeIndexTableUpdater

    if isinstance(value, TimeIndexTableUpdater):
        found["table_update", value.update_hash] = value
    elif isinstance(value, TimeIndexTableRef):
        found["time_index_table_ref", str(value.output_table_uid)] = value
    elif _is_table_class(value):
        if value.get_meta_table_uid():
            found["table", value.get_meta_table_uid()] = value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            _live_values(getattr(value, name), found)
    elif isinstance(value, dict):
        for item in value.values():
            _live_values(item, found)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            _live_values(item, found)
    return found


class _NodeRebuilder(ConfigRebuilder):
    """Rebuild constructor arguments, including updaters, table references and table classes.

    ``argument_tables`` maps the output table uid of each updater passed as an argument
    to the import path of its table class, which a saved configuration never holds.

    With ``build=False`` the orchestrator compares saved arguments with live ones
    without building anything and without a request. What a saved form names by
    identity, an updater, a table reference or a table class, is the live value in
    ``live`` with that identity. A pydantic model is then rebuilt with real values, so
    its own field types accept them (issue #164).
    """

    def __init__(self, argument_tables: dict[str, str] | None = None, *, build: bool = True,
                 live: dict[tuple[str, str], Any] | None = None):
        self.argument_tables = argument_tables or {}
        self.build = build
        self.live = live or {}

    def _live(self, kind: str, identity: str) -> Any:
        if (kind, identity) not in self.live:
            raise NodeRebuildError(f"The saved configuration names {kind} {identity}, which no live argument holds.")
        return self.live[kind, identity]

    @property
    def registry(self):
        return {**super().registry, "kind": self._handle_kind}

    def _handle_kind(self, value: dict, **kwargs) -> Any:
        if value.get("kind") == "table_update" and "update_hash" in value:
            if not self.build:
                return self._live("table_update", value["update_hash"])
            table_uid = str(value["output_table_uid"])
            if table_uid not in self.argument_tables:
                raise NodeRebuildError(f"No table class was passed for the updater argument {value['update_hash']}.")
            found = TimeIndexTableUpdate.filter(update_hash=value["update_hash"], output_table__uid=table_uid)
            if len(found) != 1:
                raise NodeRebuildError(f"Updater argument {value['update_hash']} is not registered.")
            return rebuild_updater(str(found[0].uid), self.argument_tables[table_uid], self.argument_tables)
        if value.get("kind") == "time_index_table_ref" and "time_index_meta_table_uid" in value:
            uid = str(value["time_index_meta_table_uid"])
            return TimeIndexTableRef.from_uid(uid) if self.build else self._live("time_index_table_ref", uid)
        return {key: self.rebuild(item, **kwargs) for key, item in value.items()}

    def _handle_complex_type(self, value: dict, **kwargs) -> Any:
        if value.get("__type__") != "platform_time_index_meta_table":
            return super()._handle_complex_type(value, **kwargs)
        # A table class in a config is saved with its table uid and its import address.
        table_uid, path = str(value["uid"]), f"{value['module']}:{value['qualname']}"
        return _table_class(table_uid, path) if self.build else self._live("table", table_uid)


def _output_table_uid(table_update) -> str:
    output_table = table_update.output_table
    return str(getattr(output_table, "uid", output_table))


def rebuild_updater(update_uid: str, output_table: str, argument_tables: dict[str, str] | None = None):
    """Build the updater of a registered update from its saved configuration.

    ``output_table`` is the import path of its table class, ``module:qualname``. The
    rebuilt updater must be the saved one: its table and its update hash are checked.
    """
    table_update = TimeIndexTableUpdate.get(uid=str(update_uid))
    saved = dict(table_update.build_configuration)
    class_path = saved["table_updater_class_import_path"]
    namespace = saved.get("hash_namespace") or ""
    updater_class = _import_path(f"{class_path['module']}:{class_path['qualname']}")
    table_class = _table_class(_output_table_uid(table_update), output_table)
    arguments = _NodeRebuilder(argument_tables).rebuild(
        {name: value for name, value in saved.items() if name not in _NOT_ARGUMENTS})
    with hash_namespace(namespace) if namespace else disable_hash_namespace():
        updater = updater_class(**arguments, output_table=table_class)
    if updater.update_hash != table_update.update_hash:
        raise NodeRebuildError(
            f"{updater_class.__qualname__} rebuilt from the saved configuration of update {update_uid} "
            f"has the hash {updater.update_hash}, not {table_update.update_hash}."
        )
    return updater


def _differs(live: Any, rebuilt: Any, tables: dict[str, str]) -> bool:
    """Whether a live constructor argument is not what its saved form rebuilds to."""
    from .updaters import TimeIndexTableUpdater

    if isinstance(live, TimeIndexTableUpdater):
        tables.update(node_arguments(live)["argument_tables"])
        tables[live.output_table_uid] = _importable_path(live.output_table, "Table class")
        return not isinstance(rebuilt, TimeIndexTableUpdater) or rebuilt.update_hash != live.update_hash
    if isinstance(live, TimeIndexTableRef):
        return (not isinstance(rebuilt, TimeIndexTableRef)
                or str(rebuilt.output_table_uid) != str(live.output_table_uid))
    if type(live) is not type(rebuilt):
        return True
    if isinstance(live, BaseModel):
        # Field by field, so an updater a model holds is checked as one and its table sent.
        return any(_differs(getattr(live, name), getattr(rebuilt, name), tables) for name in type(live).model_fields)
    if isinstance(live, dict):
        return live.keys() != rebuilt.keys() or any(_differs(live[key], rebuilt[key], tables) for key in live)
    if isinstance(live, list | tuple):
        return len(live) != len(rebuilt) or any(_differs(a, b, tables) for a, b in zip(live, rebuilt, strict=True))
    return live != rebuilt


def node_arguments(updater: TimeIndexTableUpdater) -> dict[str, Any]:
    """Check that an updater rebuilds in another process and return what its node Job run needs.

    The check runs in the orchestrator, on the live updater, before anything starts and
    without a request: each constructor argument is rebuilt from its saved form and
    compared with the live one. A date that comes back as text, or a class with no
    import address, is refused here and names the updater and the argument.
    """
    name = f"{type(updater).__qualname__} ({updater.update_hash})"
    _importable_path(type(updater), "Updater class")
    output_table = _importable_path(updater.output_table, "Table class")
    saved = {key: value for key, value in updater.local_initial_configuration.items() if key not in _NOT_ARGUMENTS}
    live = {key: value for key, value in updater.build_configuration.items() if key not in _NOT_ARGUMENTS}
    if saved.keys() != live.keys():
        raise NodeRebuildError(f"{name}: the saved configuration holds other arguments than the constructor took.")
    tables: dict[str, str] = {}
    held = _live_values(live, {})
    for (kind, _), value in held.items():
        if kind == "table":
            # A table class a config holds is saved with its import address and imported by it.
            _importable_path(value, "Table class")
    rebuilder = _NodeRebuilder(build=False, live=held)
    for argument, value in live.items():
        try:
            differs = _differs(value, rebuilder.rebuild(saved[argument]), tables)
        except NodeRebuildError:
            raise
        except Exception as error:
            raise NodeRebuildError(f"{name}: argument {argument!r} cannot be rebuilt: {error}") from error
        if differs:
            raise NodeRebuildError(
                f"{name}: argument {argument!r} does not rebuild from its saved form. "
                "Pass it inside the updater's pydantic config, where its type is kept."
            )
    return {"output_table": output_table, "argument_tables": tables}


# --- The node Job run -------------------------------------------------------------------


def run_updater_node(argv: list[str] | None = None) -> None:
    """Entry point of a node Job: execute one node of an open invocation.

    The orchestrator passes the arguments; a repository's node Job script only calls
    this function. Exits non-zero when the node did not succeed, so the platform's
    view of the Job run agrees with the invocation's graph.
    """
    parser = argparse.ArgumentParser(description="Execute one updater node of an open invocation.")
    parser.add_argument("--update-uid", required=True, help="The node to run.")
    parser.add_argument("--invocation-uid", required=True, help="The invocation it belongs to.")
    parser.add_argument("--execution-uid", required=True, help="The invocation's execution UUID.")
    parser.add_argument("--output-table", required=True, help="Import path of the node's table class, module:qualname.")
    parser.add_argument("--argument-table", action="append", default=[], metavar="TABLE_UID=MODULE:QUALNAME",
                        help="Table class of an updater passed as a constructor argument.")
    args = parser.parse_args(argv)

    from metatables.client.endpoint import api_endpoint_scope
    from metatables.client.runtime_context import get_runtime_context

    from .runner import UpdateRunner

    with api_endpoint_scope():
        get_runtime_context()
        updater = rebuild_updater(
            args.update_uid, args.output_table, dict(item.split("=", 1) for item in args.argument_table))
        outcome = UpdateRunner(
            [updater], update_tree=False, execution_uid=args.execution_uid,
            invocation_uid=args.invocation_uid, owns_invocation=False,
        ).run()[0]
    if outcome.state != "succeeded":
        raise SystemExit(1)


# --- The orchestrator -------------------------------------------------------------------


def _hosted_runtime() -> bool:
    """Whether the selected API is a deployed one: a loopback development API has no release."""
    from metatables.client.endpoint import resolve_api_endpoint

    return resolve_api_endpoint().release_uid is not None


def require_job_mode(runner: UpdateRunner) -> None:
    """Refuse, before anything starts, a run that cannot execute in Job runs."""
    limit = runner.max_parallel_nodes
    if isinstance(limit, bool) or not isinstance(limit, int) or (limit != -1 and limit < 1):
        raise ValueError("max_parallel_nodes is -1 for no limit, or a positive number of node Job runs.")
    if runner.override_update_stats is not None:
        raise JobModeError(
            "override_update_stats is a live object and cannot reach a node Job run. "
            "Run without node_job to use it."
        )
    if not _hosted_runtime():
        raise JobModeError(
            "node_job needs a hosted runtime: a node Job run cannot reach a local API. "
            "Run without node_job on a local runtime."
        )


def _find_node_job(name: str):
    from mainsequence.client.models_helpers import Job

    jobs = list(Job.filter(name=name, timeout=REQUEST_TIMEOUT))
    if len(jobs) != 1:
        raise JobModeError(
            f"This branch has {len(jobs)} Jobs named {name!r}; exactly one is needed. "
            "Declare the node Job in the repository's workflow file and deploy it."
        )
    job = jobs[0]
    if str(job.image_status or "").lower() != "ready":
        raise JobModeError(f"The image of the node Job {name!r} is not ready yet.")
    if not job.workload_user_uid:
        raise JobModeError(f"The node Job {name!r} has no workload User yet. Deploy its workflow file.")
    return job


def _synchronize_saved_configuration(updater: TimeIndexTableUpdater) -> None:
    """Make the saved configuration the live one, so a node rebuilds what this process holds.

    An update keeps the configuration it was first registered with. A field outside the
    hash can differ since then; code wins, as it does for the graph.
    """
    table_update = updater.table_update
    local = updater.local_initial_configuration
    if table_update.build_configuration != local:
        table_update.patch(build_configuration=local)
        table_update.build_configuration = dict(local)


def _job_run_status(job_run_uid: str, timeout: int = REQUEST_TIMEOUT) -> str:
    from mainsequence.client.models_helpers import JobRun

    return str(JobRun.get_by_uid(job_run_uid, timeout=timeout).status or "").upper()


def _job_run_active(job_run_uid: str) -> bool:
    return _job_run_status(job_run_uid) in ACTIVE_JOB_RUN_STATUSES


def _abort_job_run(job_run_uid: str) -> None:
    """Stop a Job run. A run that already finished keeps its status and raises nothing."""
    from mainsequence.client.models_helpers import JobRun

    JobRun.abort_by_uid(job_run_uid, timeout=STOP_REQUEST_TIMEOUT)


def _cancelled(logger) -> bool:
    """Whether a person cancelled the Job run this process is.

    The platform records ``ABORTED`` for a cancel only. A run it stops for its maximum
    runtime, or a node the cluster evicts, keeps another status.
    """
    own = platform_job_reference()
    if own is None:
        return False
    for attempt in range(OWN_STATUS_READS):
        if attempt:
            time.sleep(OWN_STATUS_READ_SECONDS)
        try:
            if _job_run_status(own, STOP_REQUEST_TIMEOUT) == "ABORTED":
                return True
        except Exception as error:
            logger.info(f"This run's own Job run {own} could not be read ({type(error).__name__}).")
            return False
    return False


def _start_refusal(name: str, node_job: str, error: Exception) -> NodeJobRunError:
    """Why the platform started no Job run for a node, with what to fix."""
    if type(error).__name__ == "PermissionDeniedError":
        return NodeJobRunError(
            f"{name}: this run may not start a run of the node Job {node_job!r} with its own size. "
            f"Give the orchestrator `policy: sized_runner` on it in the workflow file. ({error})"
        )
    payload = getattr(error, "payload", None)
    return NodeJobRunError(f"{name}: the platform started no run of the node Job {node_job!r}: {payload or error}")


def execute_in_jobs(runner: UpdateRunner) -> list[UpdaterOutcome]:
    """Execute every node of the runner's plan in its own run of the node Job."""
    producers = runner._producers
    job = _find_node_job(runner.node_job)
    arguments, resources = {}, {}
    for uid, updater in producers.items():
        arguments[uid] = node_arguments(updater)
        resources[uid] = updater.node_resources().as_run_arguments()
        _synchronize_saved_configuration(updater)

    invocation_uid = str(uuid4())
    TableUpdateRun.open_invocation(
        invocation_uid=invocation_uid, graph_plan=runner.graph_plan, execution_uid=runner.execution_uid,
        job_run_uid=platform_job_reference(), node_runner_user_uid=str(job.workload_user_uid),
    )
    runner.invocation_uid, runner._invocation_open = invocation_uid, True

    def label(uid: str) -> str:
        return f"{type(producers[uid]).__qualname__} ({producers[uid].update_hash})"

    def states() -> dict[str, dict]:
        graph = TableUpdateRun.get_invocation_graph(invocation_uid)
        return {node["uid"]: node for node in graph["nodes"] if node["kind"] == "update"}

    launched: dict[str, str] = {}
    liveness_read: dict[str, float] = {}
    succeeded: set[str] = set()
    ended: set[str] = set()
    lost: set[str] = set()
    errors: dict[str, BaseException] = {}

    def fail(uid: str, error: BaseException) -> None:
        runner.logger.error(str(error))
        errors[uid] = error
        ended.add(uid)
        lost.update(runner._needed_by[uid])

    def settle(uid: str, node: dict, *, container_ended: bool) -> None:
        if node["state"] in SUCCESS:
            succeeded.add(uid)
            ended.add(uid)
        elif node["state"] == "failed":
            fail(uid, NodeJobRunError(f"{label(uid)} failed in Job run {launched[uid]}; read that run's logs."))
        elif container_ended:
            if node["state"] == "running":
                # The node never reported its end: end its execution so the graph is settled.
                producers[uid].table_update.set_end_of_execution(
                    table_update_run_uid=node["run_uid"], error_on_update=True, threaded_request=False)
            fail(uid, NodeJobRunError(
                f"Job run {launched[uid]} of {label(uid)} ended before the node reported its end."))

    def stop_nodes() -> None:
        """Stop the node Job runs still going and end their nodes, so the invocation can close."""
        going = sorted(launched.keys() - ended)
        if not going:
            return

        def together(request, uids: list[str]) -> dict[str, BaseException | None]:
            """``request(uid)`` for every uid at the same time; the error of each, or ``None``."""
            def attempt(uid: str) -> BaseException | None:
                try:
                    request(uid)
                except Exception as error:
                    return error
                return None

            # Each thread reads the API endpoint and the log context of this one.
            futures = {uid: pool.submit(contextvars.copy_context().run, attempt, uid) for uid in uids}
            return {uid: future.result() for uid, future in futures.items()}

        with ThreadPoolExecutor(max_workers=min(len(going), STOP_WORKERS)) as pool:
            refused = together(lambda uid: _abort_job_run(launched[uid]), going)
            # Read after the stops: a node that started meanwhile is running here.
            current = states()
            unended = [uid for uid in going if refused[uid] is None and current[uid]["state"] == "running"]
            failed = together(lambda uid: producers[uid].table_update.set_end_of_execution(
                table_update_run_uid=current[uid]["run_uid"], error_on_update=True, reason="process_stopped",
                threaded_request=False, timeout=STOP_REQUEST_TIMEOUT), unended)
        for uid in going:
            if refused[uid] is not None:
                runner.logger.error(
                    f"Job run {launched[uid]} of {label(uid)} could not be stopped "
                    f"({type(refused[uid]).__name__}: {refused[uid]}); it keeps running.")
            elif failed.get(uid) is not None:
                runner.logger.error(f"{label(uid)} could not be ended ({type(failed[uid]).__name__}: {failed[uid]}).")
            else:
                runner.logger.warning(f"Stopped Job run {launched[uid]} of {label(uid)}.")

    try:
        while True:
            current = states()
            for uid in sorted(launched.keys() - ended):
                settle(uid, current[uid], container_ended=False)
                if uid in ended or time.monotonic() - liveness_read[uid] < LIVENESS_SECONDS:
                    continue
                liveness_read[uid] = time.monotonic()
                if not _job_run_active(launched[uid]):
                    # The node may have reported its end between the two reads.
                    settle(uid, states()[uid], container_ended=True)
            for uid in runner._order:
                if uid in launched or uid in errors or not runner._runs(uid, lost):
                    continue
                if not runner._upstream[uid] <= succeeded:
                    continue
                if runner.max_parallel_nodes != -1 and len(launched.keys() - ended) >= runner.max_parallel_nodes:
                    break
                command_args = [
                    "--update-uid", uid, "--invocation-uid", invocation_uid,
                    "--execution-uid", runner.execution_uid, "--output-table", arguments[uid]["output_table"],
                ]
                for table_uid, path in sorted(arguments[uid]["argument_tables"].items()):
                    command_args += ["--argument-table", f"{table_uid}={path}"]
                try:
                    started = job.run_job(timeout=REQUEST_TIMEOUT, command_args=command_args, **resources[uid])
                except Exception as error:
                    fail(uid, _start_refusal(label(uid), runner.node_job, error))
                    continue
                launched[uid] = str(started["job_run_uid"])
                liveness_read[uid] = time.monotonic()
                runner.logger.info(f"Started {label(uid)} in Job run {launched[uid]}.")
            if not launched.keys() - ended:
                break
            time.sleep(POLL_SECONDS)
    except SystemExit:
        # The platform is stopping this process. When a person cancelled it, the run ends
        # together: its node Job runs are stopped too, and the caller closes the invocation.
        try:
            if _cancelled(runner.logger):
                runner.logger.warning("This Job run was cancelled; stopping the node Job runs it started.")
                stop_nodes()
        except Exception:
            runner.logger.exception("The node Job runs of the cancelled run could not be stopped.")
        raise

    runner._close_invocation_if_open()
    results = dict.fromkeys(succeeded)
    return [runner._outcome(updater, succeeded, results, errors, lost) for updater in runner.updaters]
