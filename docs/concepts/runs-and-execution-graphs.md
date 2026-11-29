# Runs and execution graphs

A **run** records one execution of a configured updater. Running the same updater
again creates a different run, even on the same day or with the same input data.
An updater definition answers **what produces this table?** A run answers
**what happened when that producer was executed?**

## Definitions, attempts, and invocations

| Concept | Meaning |
| --- | --- |
| Updater definition | A `TimeIndexTableUpdate`: one configured producer, its output table, and its declared dependencies. It persists across executions. |
| Run / attempt | A `TableUpdateRun`: one execution of one updater, with its own UID, timestamps, result, and log correlation. It covers that updater's own work and nothing else. |
| Invocation | One run of a graph of updaters: `updater.run()` or `run_updaters([...])`. It has its own UID, timing and outcome, and every attempt made in it links to it. |
| Head | An updater of the invocation's graph that no other updater in it depends on. `updater.run()` has one head; `run_updaters([...])` can have several. |
| Dependency attempt | An attempt of an updater that a head needs, directly or not. |
| Historical execution graph | The plan saved for the invocation, plus each updater node's recorded execution state. |
| Definition graph | The currently registered updater/table relationships. These can change and do not describe a particular execution. |

The graph is an extension of existing run history, not a separate scheduling or
job system. An invocation of one updater with no executable dependencies still
has a valid graph: its updater and output table.

## Example: prices, returns, and volatility

The tutorial's `DailyReturns` updater depends on `RecordedPrices`.
`RecordedPrices` writes `daily_close`; `DailyReturns` writes `daily_return`.
The tutorial also has a `RollingVolatility` updater that depends on that same
configured `DailyReturns` producer and writes `rolling_volatility`.

```mermaid
flowchart LR
    Prices["RecordedPrices: dependency attempt"] -->|writes| Close["daily_close table"]
    Prices -->|dependency of| Returns["DailyReturns: head"]
    Returns -->|writes| ReturnTable["daily_return table"]
```

Calling `DailyReturns` at 09:00 creates an invocation with, when dependency
execution is enabled, an attempt for `RecordedPrices` and then one for
`DailyReturns`. Calling it again at 14:00 creates a new invocation, new run UIDs
and a new saved graph. The 14:00 result never replaces the 09:00
result. If the later price update fails, that invocation can show `RecordedPrices`
as failed and `DailyReturns` as blocked while the earlier graph remains successful.

The tutorial selects its head per invocation with `--root returns` or
`--root volatility`. Invoking volatility makes returns a dependency attempt;
invoking returns makes it the head. This does not change the return
producer's definition or identity. The example calls only the chosen updater's
`run()` and lets the library execute dependencies and record node states.

The return updater raises a simulated error with 50% probability per calculation
attempt. With returns as the head, that node fails. With volatility as the head, the
failed returns dependency blocks volatility, which is then never started. Both invocations fail;
earlier successful graphs and published observations remain available. Successful
repeats can be empty updates because the recorded fixture is finite.

Edges distinguish updater dependencies, explicitly declared table inputs
(`reads`), and updater outputs (`writes`). A table node represents input/output
context. It is not an attempt and has no success or failure state of its own.
Foreign keys do not create updater dependencies. A read-only `TimeIndexTableRef`
adds a table input without scheduling that table's producer.

## Several updaters in one invocation

`run_updaters([a, b, c])` runs several updaters as one invocation. Their dependency
graphs are joined into one graph keyed by updater identity, so a dependency that
several of them share runs once, and every node runs after its dependencies.

```mermaid
flowchart LR
    Prices --> A["Rebalance A (head)"]
    Prices --> B["Rebalance B (head)"]
    Prices --> C["Rebalance C (head)"]
    CalX["Calendar X"] --> A
    CalX --> B
    CalY["Calendar Y"] --> C
```

Run one by one, the three rebalances execute nine updates, `Prices` three times.
Run together they execute six, each once. The updaters passed are only where the
graph starts: one that is also another's dependency runs once, as an inner node,
and is not a head.

A node that fails blocks only what needs it. After a failure a node still runs
when a head that can still succeed needs it, so the other heads finish. With one
head any failure stops the run at once.

## Where the nodes run

The process that calls `run()` or `run_updaters()` builds the plan from code. Where the
nodes then execute is chosen once, for the whole invocation:

| | In-process | Job mode |
| --- | --- | --- |
| Chosen with | No `node_job` | `node_job="<name of the node Job>"` |
| Each node runs | In the calling process, one at a time | In its own run of one Main Sequence Job |
| Independent nodes | Wait for each other | Run at the same time |
| The invocation is opened by | The first node's start | The calling process, the orchestrator, before any node starts |
| The invocation is closed by | The last node's end | The orchestrator |

In Job mode the orchestrator and a node never talk to each other. Each node reports its
start and its end to the API, as every update does, and the orchestrator reads the
invocation's graph. A node's state comes from that report, not from its Job run: a Job
run that ends cleanly does not prove the rows were written. The saved graph is the same
in both modes; in Job mode each attempt carries the uid of its own Job run. Job mode
needs a hosted runtime. See
[Run a graph in parallel](../client/run-updaters-in-parallel.md).

## What a run captures

Before calculation starts, the client submits the invocation's dependency plan
through the API. The API validates and saves its updater/table identities, labels,
edges, and execution options. That topology remains fixed. As work progresses,
the API records states and timing against the nodes of that same graph.

| Node state | Meaning in this invocation |
| --- | --- |
| Pending | Planned work has not started. |
| Running | Calculation started, with no recorded completion yet. Admin labels this “Started · unfinished.” |
| Succeeded | This attempt completed successfully, including a successful empty update. |
| Failed | This attempt failed. |
| Blocked | A dependency failed before this updater could calculate. |
| Skipped | The executor explicitly skipped calculation and recorded why. |
| Not run | The invocation ended before reaching this planned work. |

The invocation's duration covers every node. Each attempt's duration is that
updater's own work: a node starts only when its dependencies are done, heads included.
Invocations recorded before this model keep their old shape, where the head's
attempt opened first and spanned its dependencies.
An unfinished run records the last reported progress; it does not prove that a
process is still alive. Missing logs do not imply success, failure, or a skip.

The snapshot contains execution metadata, **not a snapshot of table rows**.
Changing an updater's definition later does not rewrite its historical graph.
Current table permissions still apply: inaccessible nodes are omitted and the
graph is marked partial. Records created without graph capture show
**Historical graph unavailable** rather than reconstructing old topology from
today's definitions.

## Runs in Admin

**Runs** lists recorded attempts by default. Use **Invocations** to list one row
per invocation, named by its heads. The compact history on the left identifies each
run by date/time, source updater, outcome indicator, and duration. Selecting a row
shows that Run's UID, timestamps, outcome and duration on the right, and whether
it is a head or a dependency. **Invocation** opens the invocation by its own UID
with no attempt selected, which is how a head that never ran is reached.
The saved graph supplies execution context; the invocation's identity and metrics
do not replace the selected record's summary or actions. Filter by updater, outcome,
or start time. Each attempt remains separate, even within the same invocation;
dependency attempts are indented under its heads when both are listed.
History can be collapsed to give the run the full width without changing the
selected run.

A table's **Updates** tab lists attempts by producers of that table. An updater's
**Historical Updates** tab lists its attempts. These include executions made as
dependencies: selecting one shows its whole invocation with that attempt's row
highlighted.

The **Invocation** timeline draws the saved graph on the invocation's clock: one
row per updater attempt, dependencies first, with the attempt record, the reported
calculation and the wait for dependencies. Log events sit on their attempt's row.
Selecting a row opens that attempt. **Lineage graph** shows the saved table and
updater topology on demand: always the whole graph of the invocation, whichever
attempt was opened, with every head marked. **Logs** below reads the whole invocation in time
order, or **This attempt** only, and remains visible when history is collapsed.
Refresh preserves the selected run. The run is retained in the URL, so sharing or
reopening it identifies the same execution.

## Ownership and logs

Main Sequence Jobs decides **when to invoke** application code. The MetaTables
client executes updater dependencies and reports progress; the MetaTables API
stores the run history. One platform job may produce several MetaTables invocations,
and a local Python invocation needs no platform job.

Logs belong to exact attempt run UIDs, with a shared execution UUID for correlation
across an invocation. They are read separately from the graph, per attempt or
merged across the invocation's attempts. Local runtime
captures structured logs in files, which the API serves. Hosted capture uses platform
logging: the lines stay in the platform's log store, and whoever reads them needs the
platform's read on the Job that ran. Expired logs do not erase the saved graph or
recorded outcome.

For filters, API examples, retention limitations, and operational details, see
[Run history and graphs](../operations/run-history.md) and
[Run logs](../operations/run-logs.md). For producer authoring, see
[Build an updater](../client/build-an-updater.md).
