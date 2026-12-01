# Standard Library Imports
from __future__ import annotations

import datetime
import gc
import json
import secrets
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

# Third-Party Library Imports
import numpy as np
import pandas as pd
import structlog.contextvars as cvars

# Instrumentation and Logging
from mainsequence.instrumentation import TracerInstrumentator
from opentelemetry import context as trace_context
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, Status, StatusCode, TraceFlags

# Client and ORM Models
from metatables.client.endpoint import api_endpoint_scope
from metatables.client.runtime_context import get_runtime_context
from metatables.models.base import UpdateExecutionActiveError
from metatables.models.dtype_codec import (
    DATE,
    LOCAL_DATETIME_NAIVE,
    TIMESTAMP_TZ,
    normalize_dtype_token,
    pandas_dtype_to_token,
    serialize_remote_value,
    sqlalchemy_type_to_token,
)
from metatables.models.statistics import BaseUpdateStatistics
from metatables.models.updates import TableUpdateRun, TimeIndexTableUpdateDetails
from metatables.updaters.instrumentation import tracer
from metatables.updaters.namespacing import hash_namespace
from metatables.updaters.run_logging import (
    configure_run_logging,
    platform_job_reference,
    run_log_context,
)
from metatables.updaters.stop_signal import report_end_when_stopped

if TYPE_CHECKING:
    from .updaters import TimeIndexTableUpdater


# Custom Exceptions
class DependencyUpdateError(Exception):
    pass


class UpdateHeldError(Exception):
    """This run's own update was held by another run that failed or outlasted the wait."""


class UpdatersFailedError(Exception):
    """One or more updaters passed to ``run_updaters`` did not succeed.

    Raised after everything that could still run has run. ``outcomes`` holds the
    outcome of every updater passed, in the order passed.
    """

    def __init__(self, outcomes: Sequence[UpdaterOutcome]):
        self.outcomes = list(outcomes)
        failed = [f"{outcome.updater.update_hash} ({outcome.state})"
                  for outcome in self.outcomes if outcome.state not in ("succeeded", "skipped")]
        super().__init__("Updaters did not succeed: " + ", ".join(failed))


@dataclass
class UpdaterOutcome:
    """What happened to one updater in a run (ADR 0031).

    ``state`` is ``succeeded``, ``failed`` (its own calculation), ``blocked`` (a
    dependency failed), ``skipped`` (a head of a dependencies-only run) or ``not_run``.
    ``error`` is the updater's own error, or the one that stopped it.
    """

    updater: TimeIndexTableUpdater
    state: str
    result: LocalUpdateResult = None
    error: BaseException | None = None


@contextmanager
def _namespace_of(updater):
    """Activate the updater's own hash namespace, so ``dependencies()`` built here share it."""
    namespace = getattr(updater, "hash_namespace", "")
    if namespace:
        with hash_namespace(namespace):
            yield
    else:
        yield


# How long a run waits for an update that another Job run is updating (MetaTables #148, #153).
DEPENDENCY_WAIT_SECONDS = 30 * 60
# How often a waiting run asks the platform whether the holder's Job run is alive (ADR 0036).
HOLDER_LIVENESS_SECONDS = 30.0
END_STOPPED_HOLDER_TIMEOUT = 30


def _job_run_stopped(job_run_uid: str, logger) -> bool:
    """Whether the platform says this Job run is over, read with this process's own access.

    ``False`` when the platform refuses the read or does not answer: a holder this
    process may not judge is waited for (ADR 0036).
    """
    from metatables.updaters.job_mode import _job_run_active

    try:
        return not _job_run_active(job_run_uid)
    except Exception as error:
        logger.info(f"Job run {job_run_uid} of the holding run could not be read ({type(error).__name__}); waiting.")
        return False


def _ended_run(run_uid: str, deadline: float, end_stopped, logger) -> tuple[TableUpdateRun, str]:
    """The run that holds an update, and how the wait for it ended (ADR 0036).

    - ``ended``: the run reported its end.
    - ``stopped``: its Job run was over and it had reported no end, so ``end_stopped``
      ended it as failed.
    - ``no_job_run``: it runs in no Job run. Nothing can tell whether its process is
      alive, so it is not waited for.
    - ``running``: it is still running at ``deadline``.
    """
    delay = 1.0
    liveness_read = None
    while True:
        run = TableUpdateRun.get(pk=run_uid)
        if run.update_time_end is not None:
            return run, "ended"
        job_run_uid = (getattr(run, "log_capture", None) or {}).get("job_run_uid")
        if not job_run_uid:
            return run, "no_job_run"
        if liveness_read is None:
            logger.info(f"Run {run_uid} is updating it in Job run {job_run_uid}; waiting for it.")
        if liveness_read is None or time.monotonic() - liveness_read >= HOLDER_LIVENESS_SECONDS:
            liveness_read = time.monotonic()
            if _job_run_stopped(job_run_uid, logger):
                # The holder may have reported its end between the two reads.
                run = TableUpdateRun.get(pk=run_uid)
                if run.update_time_end is not None:
                    return run, "ended"
                try:
                    end_stopped(run_uid)
                except Exception as error:
                    # Another waiting run may have ended it first; the next read tells.
                    logger.info(f"Run {run_uid} could not be ended ({type(error).__name__}); reading it again.")
                else:
                    return TableUpdateRun.get(pk=run_uid), "stopped"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return run, "running"
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 15.0)


def _start_when_free(start, subject: str, logger, error_class: type[Exception], end_stopped):
    """``start()``, waiting while another Job run holds the update (MetaTables #148, #153).

    When the holding run succeeds the update is started again; when it failed, or is
    still running after ``DEPENDENCY_WAIT_SECONDS``, ``error_class`` names it. A holder
    whose Job run stopped without reporting its end is ended by ``end_stopped`` and the
    update is started again. A holder with no Job run is not waited for: ``error_class``
    names it at once (ADR 0036).
    """
    deadline = time.monotonic() + DEPENDENCY_WAIT_SECONDS
    while True:
        try:
            return start()
        except UpdateExecutionActiveError as active:
            if active.run_uid is None:
                raise
            holder, outcome = _ended_run(active.run_uid, deadline, end_stopped, logger)
            if outcome == "no_job_run":
                raise error_class(
                    f"{subject} is held by run {active.run_uid}, which has no Job run: nothing can "
                    "tell whether its process is alive, so it is not waited for. Run again when it "
                    "ends. If its process is gone, end that run as failed first."
                ) from active
            if outcome == "running":
                raise error_class(
                    f"{subject} was still being updated by run {active.run_uid} "
                    f"after waiting {DEPENDENCY_WAIT_SECONDS} s."
                ) from active
            if outcome == "stopped":
                logger.warning(
                    f"{subject} was held by run {active.run_uid}, whose Job run stopped without "
                    "reporting its end. That run is ended as failed; starting the update."
                )
            elif holder.error_on_update:
                raise error_class(
                    f"{subject} failed in run {active.run_uid}, which another process ran."
                ) from active


LocalUpdateResult = None | pd.DataFrame | Sequence[Any]


def _is_nullish(value: Any) -> bool:
    if value is None:
        return True
    try:
        is_na = pd.isna(value)
    except (TypeError, ValueError):
        return False
    if isinstance(is_na, (bool, np.bool_)):
        return bool(is_na)
    return False


def _validate_json_compatible_values(column_name: str, values: Sequence[Any]) -> None:
    for value in values:
        if _is_nullish(value):
            continue
        try:
            json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"Column '{column_name}' is declared as json/jsonb but contains "
                f"a non-JSON-serializable value: {value!r}"
            ) from exc


def _validate_uuid_compatible_values(column_name: str, values: Sequence[Any]) -> None:
    for value in values:
        if _is_nullish(value) or isinstance(value, UUID):
            continue
        try:
            UUID(str(value))
        except (TypeError, ValueError, AttributeError) as exc:
            raise TypeError(
                f"Column '{column_name}' is declared as uuid but contains "
                f"a non-UUID value: {value!r}"
            ) from exc


def _validate_string_compatible_values(column_name: str, values: Sequence[Any]) -> None:
    for value in values:
        if _is_nullish(value):
            continue
        if not isinstance(value, str):
            raise TypeError(
                f"Column '{column_name}' is declared as string but contains "
                f"a non-string value: {value!r}"
            )


def _validate_declared_record_dtype(
    *,
    column_name: str,
    declared_dtype: str,
    actual_dtype: Any,
    values: Sequence[Any],
    remote_dtypes: bool = True,
    allow_naive_datetime: bool = False,
) -> None:
    normalized_declared_dtype = normalize_dtype_token(
        declared_dtype,
        remote=remote_dtypes,
        allow_naive_datetime=allow_naive_datetime,
    )
    if normalized_declared_dtype in {"json", "jsonb"}:
        _validate_json_compatible_values(column_name, values)
        return
    if normalized_declared_dtype == "uuid":
        _validate_uuid_compatible_values(column_name, values)
        return
    if normalized_declared_dtype in {DATE, TIMESTAMP_TZ}:
        for value in values:
            try:
                serialize_remote_value(value, normalized_declared_dtype)
            except Exception as exc:
                raise TypeError(
                    f"Column '{column_name}' is declared as {declared_dtype} "
                    f"but contains an incompatible temporal value: {value!r}"
                ) from exc
        return

    try:
        normalized_actual_dtype = pandas_dtype_to_token(
            actual_dtype,
            remote=remote_dtypes,
            allow_naive_datetime=allow_naive_datetime,
        )
    except ValueError as exc:
        raise TypeError(
            f"Column '{column_name}' is declared as {declared_dtype} "
            f"but DataFrame dtype is {actual_dtype}"
        ) from exc

    if normalized_declared_dtype == "string":
        _validate_string_compatible_values(column_name, values)
        return
    if normalized_declared_dtype == LOCAL_DATETIME_NAIVE:
        if remote_dtypes:
            raise TypeError(
                f"Column '{column_name}' is declared as {declared_dtype}, "
                "but timezone-naive datetime is local-backend-only."
            )
        if normalized_actual_dtype != LOCAL_DATETIME_NAIVE:
            raise TypeError(
                f"Column '{column_name}' is declared as {declared_dtype} "
                f"but DataFrame dtype is {actual_dtype}"
            )
        return

    if normalized_actual_dtype != normalized_declared_dtype:
        raise TypeError(
            f"Column '{column_name}' is declared as {declared_dtype} "
            f"but DataFrame dtype is {actual_dtype}"
        )


def _column_attr(column: Any, *names: str) -> Any:
    for name in names:
        if isinstance(column, Mapping):
            value = column.get(name)
        else:
            value = getattr(column, name, None)
        if value not in (None, ""):
            return value
    return None


def _metatable_contract_column_dtypes_map(meta_table: Any) -> dict[str, str]:
    if meta_table is None:
        return {}

    table_contract = getattr(meta_table, "table_contract", None)
    if isinstance(table_contract, Mapping):
        contract_columns = table_contract.get("columns") or []
    else:
        contract_columns = getattr(table_contract, "columns", []) or []

    if not contract_columns:
        contract_columns = getattr(meta_table, "columns", []) or []

    if not contract_columns:
        table = getattr(meta_table, "__table__", None)
        contract_columns = list(getattr(table, "columns", []) or [])

    column_dtypes: dict[str, str] = {}
    for column in contract_columns:
        column_name = _column_attr(column, "name", "column_name")
        data_type = _column_attr(column, "data_type", "dtype")
        if data_type in (None, "") and getattr(column, "type", None) is not None:
            data_type = sqlalchemy_type_to_token(column.type, remote=True)
        if column_name in (None, "") or data_type in (None, ""):
            continue
        column_dtypes[str(column_name)] = str(data_type)
    return column_dtypes


def _physical_table_name(output_table: Any) -> str | None:
    if output_table is None:
        return None
    if isinstance(output_table, Mapping):
        table_name = output_table.get("physical_table_name")
    else:
        table_name = getattr(output_table, "physical_table_name", None)
        if table_name in (None, ""):
            table = getattr(output_table, "__table__", None)
            table_name = getattr(table, "name", None)
    return str(table_name) if isinstance(table_name, str) and table_name else None


def _require_uid(obj: Any, object_name: str) -> str:
    uid = getattr(obj, "uid", None)
    if uid in (None, ""):
        raise ValueError(f"{object_name} must have a uid.")
    return str(uid)


class UpdateRunner:
    """
    Runs one graph of updaters in the current process (ADR 0031).

    The graph is the union of the dependency graphs of the updaters passed, keyed by
    update uid, so a node several of them share runs once. A run of one updater is the
    same path with one updater passed. Every node, the heads included, is executed the
    same way: started, calculated and ended, in dependency order.
    """

    def __init__(
        self,
        table_updaters: Sequence[TimeIndexTableUpdater],
        update_tree: bool = True,
        update_only_tree: bool = False,
        override_update_stats: BaseUpdateStatistics | None = None,
        execution_uid: str | None = None,
        invocation_uid: str | None = None,
        owns_invocation: bool = True,
        node_job: str | None = None,
        max_parallel_nodes: int = -1,
    ):
        configure_run_logging()
        self.updaters = list(table_updaters)
        if not self.updaters:
            raise ValueError("At least one updater is required.")
        if override_update_stats is not None and len(self.updaters) != 1:
            raise ValueError("override_update_stats applies to a run of one updater.")
        # The node this runner executes when it is used for one node (``_start_update``).
        self.updater = self.updaters[0]
        self.logger = self.updater.logger
        self.update_tree = update_tree or update_only_tree
        self.update_only_tree = update_only_tree

        self.override_update_stats = override_update_stats
        self.execution_uid = execution_uid or str(uuid4())
        self.invocation_uid = invocation_uid
        # False in a node Job run: the invocation belongs to its orchestrator, which
        # closes it (ADR 0032).
        self.owns_invocation = owns_invocation
        # The name of the Job whose runs execute the nodes; none runs them in this process.
        self.node_job = node_job
        self.max_parallel_nodes = max_parallel_nodes
        self.graph_plan = None
        # Asked at a node's end, with its error flag: is it the last node that will run?
        self._closes: Callable[[bool], bool] | None = None
        self._closed_invocation = False
        self._invocation_open = False
        self._producers: dict[str, TimeIndexTableUpdater] = {}
        self._upstream: dict[str, set[str]] = {}
        self._heads: set[str] = set()
        self._order: list[str] = []
        self._needed_by: dict[str, set[str]] = {}

    def _prepare_run_graph(self):
        """Join the graphs of the updaters passed and freeze the plan before anything starts."""
        producers: dict[str, TimeIndexTableUpdater] = {}
        for updater in self.updaters:
            # The instance the caller passed is the one that runs.
            producers.setdefault(_require_uid(updater.table_update, "TimeIndexTableUpdate"), updater)
        if self.update_tree:
            update_map = {uid: {"updater": updater} for uid, updater in producers.items()}
            for updater in self.updaters:
                with _namespace_of(updater):
                    self._get_update_map(updater.dependencies() or {}, logger=self.logger, dependency_map=update_map)
            producers = {uid: item["updater"] for uid, item in update_map.items()}
        nodes, upstream_of = [], {}
        for uid, producer in sorted(producers.items()):
            upstream, inputs = set(), set()
            with _namespace_of(producer):
                declared = producer.dependencies() or {}
            for dependency in declared.values():
                if dependency.dependency_kind == "table_update":
                    upstream.add(_require_uid(dependency.table_update, "TimeIndexTableUpdate"))
                else:
                    inputs.add(str(dependency.output_table_uid))
            nodes.append({"update_uid": uid, "update_hash": producer.update_hash,
                          "upstream_update_uids": sorted(upstream), "input_table_uids": sorted(inputs)})
            upstream_of[uid] = upstream & producers.keys()
        self.graph_plan = {"update_tree": self.update_tree, "update_only_tree": self.update_only_tree, "nodes": nodes}
        self._producers, self._upstream = producers, upstream_of
        depended_on = {parent for parents in upstream_of.values() for parent in parents}
        self._heads = producers.keys() - depended_on
        self._order = self._dependency_order()
        self._needed_by = {uid: set() for uid in producers}
        for head in self._heads:
            pending = [head]
            while pending:
                uid = pending.pop()
                if head not in self._needed_by[uid]:
                    self._needed_by[uid].add(head)
                    pending.extend(upstream_of[uid])

    def _dependency_order(self) -> list[str]:
        """Every node after its dependencies; the heads, which nothing depends on, last."""
        remaining = {uid: set(parents) for uid, parents in self._upstream.items() if uid not in self._heads}
        ordered = []
        while remaining:
            ready = sorted(uid for uid, parents in remaining.items() if not parents)
            if not ready:
                raise DependencyUpdateError("The declared dependencies contain a cycle.")
            ordered.extend(ready)
            for uid in ready:
                del remaining[uid]
            for parents in remaining.values():
                parents.difference_update(ready)
        return ordered + sorted(self._heads)

    def _register_updates(self) -> None:
        """Find or register every update the plan names, with one request each (MetaTables #162).

        The updaters passed and, with ``update_tree``, every update they depend on run, so
        each is registered with ``get-or-create``. Without it a dependency is only an
        input: it is read, and registered only if it never was. An update reached through
        two instances is asked for once. Its dependencies are not registered here: the
        plan carries them and the API registers them when it admits it.
        """
        known: dict[tuple[str, str], Any] = {}
        pending = [(updater, True) for updater in self.updaters]
        while pending:
            updater, runs = pending.pop(0)
            key = (str(updater.output_table.get_meta_table_uid()), updater.update_hash)
            if key in known:
                updater.update_manager.set_table_update(known[key])
                continue
            with _namespace_of(updater):
                if runs or updater.table_update is None:
                    updater.verify_and_build_remote_objects()
                known[key] = updater.table_update
                declared = (updater.dependencies() or {}) if runs else {}
            pending.extend(
                (dependency, self.update_tree) for dependency in declared.values()
                if dependency.dependency_kind == "table_update"
            )

    def _start_update(
        self,
        override_update_stats: BaseUpdateStatistics | None = None,
    ) -> tuple[bool, LocalUpdateResult]:
        """Execute one TimeIndexTableUpdater update, including pre/post routines.

        The first start of an invocation carries its plan and opens it; every later
        start names the invocation. A node's calculation starts with its start.
        """
        table_update_run = self.updater.update_manager.table_update.set_start_of_execution(
            execution_uid=self.execution_uid,
            job_run_uid=platform_job_reference(),
            admission_uid=str(uuid4()),
            **({"invocation_uid": self.invocation_uid} if self.invocation_uid else {"graph_plan": self.graph_plan}),
        )
        if getattr(table_update_run, "invocation_uid", None):
            self.invocation_uid = table_update_run.invocation_uid

        error_on_last_update = True
        capture_state = {"status": "unavailable"}
        try:
            with run_log_context(
                table_update_run, update_uid=self.updater.update_manager.table_update.uid,
                output_table_uid=self.updater.output_table_uid,
                update_hash=self.updater.update_hash, execution_uid=self.execution_uid,
            ) as capture_state:
                result = self._execute_started_update(table_update_run, override_update_stats)
                error_on_last_update = result[0]
                return result
        finally:
            original_error = sys.exc_info()[0] is not None
            try:
                # The end of the last node that will run also ends the invocation.
                close = bool(self._closes is not None and self._closes(error_on_last_update))
                completion = self.updater.update_manager.table_update.set_end_of_execution(
                    table_update_run_uid=table_update_run.uid,
                    error_on_update=error_on_last_update,
                    log_capture_status=capture_state["status"],
                    **({"close_invocation": True} if close else {}),
                )
                # A node's completion must be durable before admitting its consumers.
                if hasattr(completion, "result"):
                    completion = completion.result()
                self._closed_invocation = close
                self._record_completion(completion)
                self.updater.run_post_update_routines(error_on_last_update=error_on_last_update)
            except Exception:
                if not original_error:
                    raise
                self.logger.exception("Failed to record completion or run cleanup; preserving updater failure.")

    def _record_completion(self, response) -> None:
        """Keep the update's details as the end answered them, instead of reading it again."""
        details = response.json().get("metadata", {}).get("update_details")
        table_update = self.updater.update_manager.table_update
        if details is not None and table_update is not None:
            table_update.update_details = TimeIndexTableUpdateDetails(**details)

    def _execute_started_update(self, table_update_run, override_update_stats):
        if override_update_stats is not None:
            self.updater.update_statistics = override_update_stats
        else:
            update_statistics = table_update_run.update_statistics
            # The TimeIndexTableUpdater defines how to scope its statistics
            self.updater._set_update_statistics(update_statistics)

        update_result: LocalUpdateResult = None
        error_on_last_update = False
        try:
            self.logger.debug(f"Executing update for {self.updater}.")
            update_result = self._update_local(
                table_update_run=table_update_run,
            )
        except Exception:
            error_on_last_update = True
            raise
        return error_on_last_update, update_result

    @staticmethod
    def validate_data_frame(
        df: pd.DataFrame,
        storage_class_type,
        meta_table: Any | None = None,
    ) -> None:
        """
        Performs a series of critical checks on the DataFrame before persistence.

        Args:
            df: The DataFrame returned from the TimeIndexTableUpdater's update method.

        Raises:
            AssertionError or Exception if any validation check fails.
        """
        # Check for infinite values
        df.replace([np.inf, -np.inf], np.nan, inplace=True)

        # Check that the time index is a UTC datetime
        time_index = df.index.get_level_values(0)
        if not pd.api.types.is_datetime64_ns_dtype(time_index) or str(time_index.tz) != str(
            datetime.UTC
        ):
            raise TypeError(f"Time index must be datetime64[ns, UTC], but found {time_index.dtype}")

        # Enforce backend-safe physical column names for non-local storage.
        for col, _dtype in df.dtypes.items():
            if not isinstance(col, str) or not col.islower():
                raise ValueError(f"Column name '{col}' must be a lowercase string.")
            if len(col) > 63:
                raise ValueError(f"Column name '{col}' must be 63 characters or fewer.")
        contract_column_dtypes_map = _metatable_contract_column_dtypes_map(meta_table)
        if contract_column_dtypes_map:
            column_dtypes_map = {
                column_name: normalize_dtype_token(
                    dtype,
                    remote=True,
                    allow_naive_datetime=False,
                )
                for column_name, dtype in contract_column_dtypes_map.items()
            }
        else:
            column_dtypes_map = {}

        if not column_dtypes_map:
            return

        frame_columns = {str(column_name) for column_name in df.columns}
        frame_column_lookup = {str(column_name): column_name for column_name in df.columns}
        index_names = {str(index_name) for index_name in df.index.names if index_name is not None}
        missing_record_columns = [
            column_name
            for column_name in column_dtypes_map
            if column_name not in frame_columns and column_name not in index_names
        ]
        if missing_record_columns:
            raise ValueError(
                "MetaTable contract declares columns not present in the DataFrame: "
                f"{missing_record_columns}"
            )

        for column_name, declared_dtype in column_dtypes_map.items():
            if column_name in frame_columns:
                frame_column_name = frame_column_lookup[column_name]
                values = df[frame_column_name].tolist()
                actual_dtype = df[frame_column_name].dtype
            else:
                index_values = df.index.get_level_values(column_name)
                values = index_values.tolist()
                actual_dtype = index_values.dtype

            _validate_declared_record_dtype(
                column_name=column_name,
                declared_dtype=declared_dtype,
                actual_dtype=actual_dtype,
                values=values,
                remote_dtypes=True,
                allow_naive_datetime=False,
            )

    @tracer.start_as_current_span("UpdateRunner._update_local")
    def _update_local(
        self,
        table_update_run: Any,
    ) -> LocalUpdateResult:
        """
        Calculates, validates, and persists the updater result.

        Args:
            table_update_run: Backend execution record returned by
                ``set_start_of_execution()`` for this run. The updater-specific
                ``_execute_local_update(...)`` implementation is responsible for
                interpreting any fields on this object.
        """
        with tracer.start_as_current_span("Update Calculation") as update_span:
            try:
                update_result = self.updater._execute_local_update(
                    table_update_run=table_update_run,
                )
                update_span.set_status(Status(StatusCode.OK))
                return update_result

            except Exception as e:
                self.logger.exception("Failed during update calculation or persistence.")
                update_span.set_status(Status(StatusCode.ERROR, description=str(e)))
                raise e
            finally:
                # The insert answered the table's statistics; without a write they are
                # the ones the start gave (MetaTables #154).
                manager = self.updater.update_manager
                written = getattr(manager, "last_write_statistics", None)
                manager.last_write_statistics = None
                if written is None and getattr(table_update_run, "update_statistics", None) is None:
                    written = manager.get_update_statistics_for_table()
                self.updater.update_statistics = written or table_update_run.update_statistics

    @staticmethod
    def _has_uninitialized_update_dependencies(
        declared_dependencies: dict[str, Any],
    ) -> bool:
        return any(
            getattr(dependency, "dependency_kind", None) == "table_update"
            and getattr(dependency, "table_update", None) is None
            for dependency in declared_dependencies.values()
        )

    def _get_update_map(
        self,
        declared_dependencies: dict[str, Any],
        logger: object,
        dependency_map: dict | None = None,
    ) -> dict[str, dict[str, Any]]:
        """
        Obtains all TimeIndexTableUpdater objects in the dependency graph by recursively
        calling the dependencies() method.

        This approach is more robust than introspecting class members as it relies
        on an explicit declaration of dependencies.

        Args:
            declared_dependencies: The explicit dependencies from which to start traversal.
            logger: Logger used for dependency traversal diagnostics.
            dependency_map: An optional dictionary to store the dependency map, used for recursion.

        Returns:
            A dictionary mapping update-process uid to TimeIndexTableUpdater info.
        """
        # Initialize the map on the first call
        if dependency_map is None:
            dependency_map = {}

        for name, dependency in declared_dependencies.items():
            dependency_kind = getattr(dependency, "dependency_kind", None)
            if dependency_kind == "time_index_table_ref":
                continue
            if dependency_kind != "table_update":
                raise TypeError(
                    f"Dependency {name!r} has unsupported dependency_kind {dependency_kind!r}."
                )

            # Ensure the dependency is initialized in the persistence layer.
            _ = dependency.update_manager
            key = _require_uid(dependency.table_update, "TimeIndexTableUpdate")

            # If we have already processed this node, skip it to prevent infinite loops
            if key in dependency_map:
                continue

            logger.debug(f"Adding dependency '{name}' to update map.")
            dependency_map[key] = {"updater": dependency}
            declared_dependencies = dependency.dependencies() or {}
            # Recursively call get_update_map on the dependency to traverse the entire graph
            self._get_update_map(
                declared_dependencies=declared_dependencies,
                logger=logger,
                dependency_map=dependency_map,
            )

        return dependency_map

    def _start_node(self, node: UpdateRunner, uid: str) -> tuple[bool, LocalUpdateResult]:
        """Start one node, waiting while another Job run updates it (MetaTables #148, #153).

        The API never lets two runs of one update overlap. When another Job run holds
        the node, this run waits for that run to end and then starts the node again:
        its data is then current, this run's graph records it, and a frame a head was
        given is still written.

        A holder whose Job run stopped without reporting its end never ends by itself.
        This run asks the platform about that Job run with its own access, ends such a
        holder as failed and starts the node. A holder with no Job run cannot be asked
        about, so this run does not wait for it and fails naming it (ADR 0036).
        """
        def end_stopped(run_uid: str) -> None:
            node.updater.table_update.set_end_of_execution(
                table_update_run_uid=run_uid, error_on_update=True, reason="process_stopped",
                threaded_request=False, timeout=END_STOPPED_HOLDER_TIMEOUT)

        if uid in self._heads:
            return _start_when_free(
                lambda: node._start_update(override_update_stats=self.override_update_stats),
                f"Update {node.updater.update_hash}", self.logger, UpdateHeldError, end_stopped,
            )
        return _start_when_free(
            node._start_update, f"Dependency {uid}", self.logger, DependencyUpdateError, end_stopped)

    def _refresh_dependency_statistics(self, updater: TimeIndexTableUpdater, ran: set[str]) -> None:
        """Give each dependency its table's current statistics before ``updater`` runs.

        A dependency that ran in this invocation takes the ones its own start or insert
        answered, even when ``dependencies()`` returned another instance of it; only a
        dependency this process did not run is read (MetaTables #162).
        """
        for dependency in (updater.dependencies() or {}).values():
            if dependency.dependency_kind == "time_index_table_ref":
                continue
            uid = _require_uid(dependency.table_update, "TimeIndexTableUpdate")
            producer = self._producers.get(uid) if uid in ran else None
            if producer is not None and producer.update_statistics is not None:
                statistics = producer.update_statistics
                dependency.update_statistics = (
                    statistics if dependency is producer else statistics.model_copy(deep=True))
            else:
                dependency.update_statistics = dependency.update_manager.get_update_statistics_for_table()

    def _runs(self, uid: str, lost: set[str]) -> bool:
        """A node runs while a head that can still succeed needs it.

        ``lost`` holds the heads a failure already stopped. With one head, the first
        failure loses it and nothing else starts. A dependencies-only run skips heads.
        """
        if self.update_only_tree and uid in self._heads:
            return False
        return bool(self._needed_by[uid] - lost)

    def _execute_nodes(self) -> list[UpdaterOutcome]:
        """Run every node of the plan in dependency order and return each passed updater's outcome."""
        results: dict[str, LocalUpdateResult] = {}
        errors: dict[str, BaseException] = {}
        succeeded: set[str] = set()
        lost: set[str] = set()
        for position, uid in enumerate(self._order):
            if not self._runs(uid, lost):
                continue
            updater = self._producers[uid]
            later = self._order[position + 1:]

            def closes(error: bool, uid=uid, later=later) -> bool:
                after = lost | self._needed_by[uid] if error else lost
                return not any(self._runs(other, after) for other in later)

            node = UpdateRunner(
                [updater], update_tree=False, execution_uid=self.execution_uid,
                invocation_uid=self.invocation_uid,
            )
            node.graph_plan = None if self.invocation_uid else self.graph_plan
            node._closes = closes if self.owns_invocation else None
            try:
                with _namespace_of(updater):
                    self._refresh_dependency_statistics(updater, succeeded)
                    _, results[uid] = self._start_node(node, uid)
                succeeded.add(uid)
            except Exception as error:
                self.logger.exception(f"Failed to update {updater.update_hash} ({uid}).")
                errors[uid] = error
                lost |= self._needed_by[uid]
            finally:
                if node.invocation_uid:
                    self.invocation_uid = node.invocation_uid
                    self._invocation_open = not node._closed_invocation
        self._close_invocation_if_open()
        return [self._outcome(updater, succeeded, results, errors, lost) for updater in self.updaters]

    def _outcome(self, updater, succeeded, results, errors, lost) -> UpdaterOutcome:
        uid = _require_uid(updater.table_update, "TimeIndexTableUpdate")
        if uid in succeeded:
            return UpdaterOutcome(updater, "succeeded", result=results[uid])
        if uid in errors:
            return UpdaterOutcome(updater, "failed", error=errors[uid])
        ancestors, pending = set(), list(self._upstream[uid])
        while pending:
            parent = pending.pop()
            if parent not in ancestors:
                ancestors.add(parent)
                pending.extend(self._upstream[parent])
        cause = next((errors[parent] for parent in self._order if parent in ancestors and parent in errors), None)
        if cause is not None:
            return UpdaterOutcome(updater, "blocked", error=cause)
        if self.update_only_tree and uid in self._heads and ancestors <= succeeded:
            return UpdaterOutcome(updater, "skipped")
        # Not needed by any head that could still succeed: the error that lost them explains it.
        return UpdaterOutcome(updater, "not_run", error=next(iter(errors.values()), None))

    def _close_invocation_if_open(self) -> None:
        """End the invocation when the run stops with nodes left that will not run."""
        if not (self.owns_invocation and self.invocation_uid and self._invocation_open):
            return
        self._invocation_open = False
        try:
            TableUpdateRun.close_invocation(self.invocation_uid)
        except Exception:
            self.logger.exception(f"Failed to close invocation {self.invocation_uid}.")

    def _execute(self) -> list[UpdaterOutcome]:
        """Run the plan whole: every node in a run of the node Job, or every node here."""
        if self.node_job:
            from . import job_mode

            return job_mode.execute_in_jobs(self)
        return self._execute_nodes()

    def run(self) -> list[UpdaterOutcome]:
        """
        Runs the graph of the updaters passed and returns the outcome of each of them.

        A node that fails does not raise here: its error is in its outcome, and in the
        outcome of every updater it stopped. Errors raised before anything started do.

        When the platform stops the process (SIGTERM), the run ends the update it
        started as failed, closes its invocation and exits (MetaTables #175).
        """
        with report_end_when_stopped() as stopped, run_trace():
            try:
                return self._run()
            finally:
                if stopped:
                    self.logger.warning("The process was asked to stop; the run reported its end.")

    def _run(self) -> list[UpdaterOutcome]:
        # Initialize tracing and set initial flags
        tracer_instrumentator = TracerInstrumentator()
        tracer = tracer_instrumentator.build_tracer()
        error_to_raise = None
        previous_context = cvars.get_contextvars()

        try:
            if self.node_job:
                from . import job_mode

                job_mode.require_job_mode(self)
            # 1. Register the updates and join the graphs into one plan.
            self._register_updates()
            hashes = ",".join(updater.update_hash for updater in self.updaters)
            cvars.bind_contextvars(
                execution_uid=self.execution_uid,
                head_table_update_hash=hashes,
            )

            with tracer.start_as_current_span(f"TimeIndexTableUpdater Run: {hashes}") as span:
                span.set_attribute("table_update_hash", hashes)
                span.set_attribute("execution_uid", self.execution_uid)
                if len(self.updaters) == 1:
                    physical_table_name = _physical_table_name(self.updater.update_manager.output_metadata)
                    if physical_table_name is not None:
                        span.set_attribute("physical_table_name", physical_table_name)
                self._prepare_run_graph()
                self.logger.debug("Run plan is set.")

                # 2. Run every node of the plan. Admitting the plan registers its edges.
                return self._execute()

        except TimeoutError as te:
            self.logger.error("The update process timed out.", error=te, exc_info=True)
            error_to_raise = te
        except Exception as e:
            self.logger.exception("An unexpected error occurred during the update run.")
            error_to_raise = e
        finally:
            self._close_invocation_if_open()
            cvars.clear_contextvars()
            cvars.bind_contextvars(**previous_context)
            # Clean up temporary attributes on the TimeIndexTableUpdater instances
            for updater in {*self.updaters, *self._producers.values()}:
                if hasattr(updater, "update_tracker"):
                    del updater.update_tracker

            gc.collect()

        # Re-raise any captured exception after cleanup
        raise error_to_raise


@contextmanager
def run_trace():
    """Make a run its own platform trace when nothing started one (ADR 0034).

    A Job run, or a run inside a release's request, is already in a trace and keeps it.
    Outside one, each call to the API would start its own trace; this one trace makes
    the run's calls, and the runs the API records for them, share one ``trace_id``.
    """
    if trace.get_current_span().get_span_context().is_valid:
        yield
        return
    span = SpanContext(secrets.randbits(128) or 1, secrets.randbits(64) or 1, is_remote=False,
                       trace_flags=TraceFlags(TraceFlags.SAMPLED))
    token = trace_context.attach(trace.set_span_in_context(NonRecordingSpan(span)))
    try:
        yield
    finally:
        trace_context.detach(token)


def run_updaters(
    updaters: Sequence[TimeIndexTableUpdater],
    *,
    update_tree: bool = True,
    update_only_tree: bool = False,
    node_job: str | None = None,
    max_parallel_nodes: int = -1,
) -> list[UpdaterOutcome]:
    """
    Run several updaters as one invocation (ADR 0031).

    Their dependency graphs are joined into one graph keyed by update uid, so a
    dependency several of them share runs once and every node runs after its
    dependencies. An updater that is passed and is also another's dependency runs once,
    in order.

    A node that fails stops only the updaters that need it; the others still run.
    Returns the outcome of every updater passed, in the order passed. When any of them
    did not succeed, raises ``UpdatersFailedError`` after everything that could run has
    run; its ``outcomes`` holds them all.

    Parameters
    ----------
    updaters : Sequence[TimeIndexTableUpdater]
        The updaters to run.
    update_tree : bool, default=True
        If ``True``, update their dependencies first. If ``False``, only the updaters
        passed run.
    update_only_tree : bool, default=False
        If ``True``, update dependencies only: the heads of the joined graph are skipped.
    node_job : str | None, default=None
        The name of the repository's node Job. When given, every node runs in its own
        run of that Job and independent nodes run at the same time (ADR 0032); an
        outcome then carries no ``result``. Without it every node runs in this process.
    max_parallel_nodes : int, default=-1
        With ``node_job``, the most node Job runs at one time; ``-1`` is no limit.
    """
    with api_endpoint_scope():
        get_runtime_context()
        outcomes = UpdateRunner(
            list(updaters), update_tree=update_tree, update_only_tree=update_only_tree,
            node_job=node_job, max_parallel_nodes=max_parallel_nodes,
        ).run()
    if any(outcome.state not in ("succeeded", "skipped") for outcome in outcomes):
        raise UpdatersFailedError(outcomes)
    return outcomes
