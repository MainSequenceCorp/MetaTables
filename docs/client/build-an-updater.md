# Build an updater

An updater writes incremental rows into an existing `PlatformTimeIndexMetaTable`.
First migrate the storage model and its dependencies. For the ledger example,
create the account row before inserting balance observations because the physical
foreign key still applies.

[The updater example](../examples/updater.py) contains `BalanceConfig`,
`BalanceUpdater`, and a deterministic sample-data function. It uses three fixed
observations so its shape and incremental behavior can be tested offline.
Replace that data source with your actual ingestion logic.

`BalanceConfig.account_uid` selects the producer partition; `start` controls its
first backfill. Both affect update identity. Descriptions belong on every config
field. The output table class is supplied to the updater, not embedded as an
ad hoc storage definition inside `update()`.

```python
from datetime import datetime, timezone
from uuid import UUID
from metatables.examples.updater import BalanceConfig, run

run(BalanceConfig(
    account_uid=UUID("your-existing-account-uuid"),
    start=datetime(2026, 1, 1, tzinfo=timezone.utc),
))
```

Use a real UUID in the example. Construction registers/resolves the producer and
requires the table's catalog binding and effective API context. Running can execute
dependencies, upload chunks, and update run history; it is not a pure constructor
or DataFrame transformation.

The example returns only observations later than its own account's last stored
row, `update_statistics.get_last_update_for_identity(account_uid)`. Update
statistics describe the whole output table, which other producers share:
`max_time_index_value` and `get_max_time_in_update_statistics()` are the newest
row of any of them, so never start one stream there. A producer of several
streams starts at the earliest of their own progress, as the tutorial's
`own_progress` does; the runner drops the rows each stream already has.
Non-empty DataFrames must have the declared index names,
`datetime64[ns, UTC]` as the first index level, and matching value-column types.

Return executable producers and read-only `TimeIndexTableRef` dependencies
explicitly from `dependencies()`. Keep the graph deterministic. Changes to input
selection belong in hashed configuration. A hash namespace changes producer
identity but leaves the output table unchanged; use a separate migrated table
when test data must be physically isolated.

The update lifecycle records execution state and run history, checks current
output edit grants, validates bounded upload chunks, and refreshes statistics.
Each invocation also saves its dependency graph and links every attempt made in it,
the dependencies' and the updater's own, to that invocation. Open **Runs** in
Admin or call `TableUpdateRun.get_graph()` to inspect that invocation and its
exact logs. Each run records `execution_uid`, shared by every attempt of one
execution, and `trace_id`, the platform trace of the request, Job run or Agent turn
that started it ([The trace that started a run](../operations/run-history.md#the-trace-that-started-a-run)).

On a hosted runtime `get_logs()` and Admin read a run's lines from the platform, with
the reader's own access to the Job run
([Who reads a hosted run's logs](../operations/run-logs.md#who-reads-a-hosted-runs-logs)).
A reader the platform refuses gets `access_required`; the runs are not affected.

To run several updaters that share dependencies, pass them together:

```python
from metatables import UpdatersFailedError, run_updaters

try:
    outcomes = run_updaters([rebalance_a, rebalance_b, rebalance_c])
except UpdatersFailedError as failure:
    for outcome in failure.outcomes:
        print(outcome.updater.update_hash, outcome.state, outcome.error)
    raise
```

Their dependency graphs are joined into one invocation, so a shared dependency runs
once. A failure stops only the updaters that need the failed node. `run_updaters`
returns one outcome per updater passed and raises `UpdatersFailedError`, which
carries them all, after everything that could run has run. Calling `run()` on each
updater in turn runs every shared dependency once per call. The tutorial runs this
with three producers that share two dependencies:
[several producers as one invocation](tutorial.md#several-producers-as-one-invocation).

When the platform stops the process during a run (a cancelled Job run, its maximum
runtime, a node eviction), the run raises `SystemExit` in the main thread, ends the
updater it started as failed, closes its invocation and exits. Do not catch
`SystemExit` or `BaseException` around a run or inside `update()`, and keep any
cleanup short: the platform kills the process 30 seconds after the signal. A SIGTERM
handler the application installed itself is put back when the run ends and is then
called.

A process that is killed without the signal reports nothing, and its updater stays
held. The next run that needs that updater notices: while it waits, it asks the
platform whether the holder's Job run is alive, ends a holder whose Job run is over as
failed, and starts. Nothing has to be declared for a holder of the same Job. A holder
with no Job run, from a laptop or a release, is not waited for: the run fails at once
and names it. See
[A run whose process stopped without reporting](../operations/run-history.md#a-run-whose-process-stopped-without-reporting).

On a hosted runtime, `run(node_job="...")` and `run_updaters([...], node_job="...")`
execute every updater in its own run of one Main Sequence Job, so independent updaters
run at the same time and each can have its own size. Two things apply when the updater
is written, before anyone runs it that way:

- **It must rebuild from its saved configuration.** Keep typed values such as dates and
  Enums inside the pydantic config, define the updater and its table class at the top
  level of a module, and read another updater's result only from its table.
- **It declares its own size in code**, outside the configuration hash:

```python
from metatables import NodeResources


class RiskModel(TimeIndexTableUpdater):
    def node_resources(self) -> NodeResources:
        return NodeResources(cpu_request="16", memory_request="64")
```

See [Run a graph in parallel](run-updaters-in-parallel.md) for the Jobs a repository
declares and the size rules.

Scheduling remains with Main Sequence Jobs. See
[Runs and execution graphs](../concepts/runs-and-execution-graphs.md) for the
concepts and [Run history and graphs](../operations/run-history.md) for API examples.
For rollback or repair of output tails, use the scoped deletion interface described
in [query and mutate](query-and-mutate.md).

## Upload completion and recovery

Output persistence uses sequential chunks capped by rows and bytes. Chunks commit independently. Retain an `operation_id` when calling `TimeIndexTableUpdate.post_data_frame_in_chunks()` for restart recovery; generic updater runs do not automatically resume an uncertain chunk. Errors retain recovery references. Follow [upload receipts and recovery](bounded-transfers.md#upload-and-recover) before resubmitting.
