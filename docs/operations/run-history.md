# Run history and execution graphs

Start with [Runs and execution graphs](../concepts/runs-and-execution-graphs.md)
for the distinction between updater definitions, invocations, heads and dependency attempts.

Each invocation, `updater.run()` or `run_updaters([...])`, records itself, one
update run per updater it executes, and a saved graph of those updaters and their
table inputs. Main Sequence Jobs owns
scheduling. MetaTables records what happened when the updater ran, whether called
from a job or a local Python process.

## Find an execution

In Admin, open **Runs**. The left-hand list shows all recorded attempts by default,
including dependency attempts and older records without a captured graph. Each
entry shows its timestamp, outcome and duration; dependency attempts are indented
under their invocation's heads when both are on the page. Select one to inspect its
invocation and logs. The filters head the list: updater, outcome, a start-time
range (last hour, 24 hours, 7 days or a custom local-time range) and
**Invocations**, which lists one row per invocation named by its heads
("RollingVolatility + 1 more"). **Clear filters** keeps the selected run.

An updater is named by its class. When several updaters of one class are shown
together, as when one class runs with several configurations, each also shows the
start of its update hash ("Rebalance · 3fa2c1"), and an invocation counts heads of
one class ("Rebalance ×3").
The URL keeps these filters and the selected run. On narrow screens, the list
appears above the run.
Use **Hide history** to give the run the full width; **Show history** restores
the same list, page, and selection.

A table's **Updates** tab and an updater's **Historical Updates** tab use the same
view, scoped to that resource. Table history includes dependency attempts; opening
one shows its whole invocation and selects the corresponding updater.

The run header names the selected record's updater, outcome, duration, start time
and UID, and says whether it is a head or a dependency of its invocation. An
attempt's duration is its own work; the invocation's duration covers every node.
Updater and output actions refer to the selected attempt; **Invocation** opens the
invocation by its own UID, with no attempt selected. A head that never ran, because
it was blocked or the run was dependencies-only, is reached that way. Records
without a graph still show their own details and logs when available.

**Invocation** draws the saved graph as a timeline: one row per updater attempt on
the invocation's clock, dependencies first. The pale bar is the attempt record,
from admission to completion; the solid bar is the calculation the node reported;
a dashed line shows the wait between its dependencies finishing and its next
recorded start. Bars take the node state's theme color. Blocked, not-run and
preparation-failed nodes show a marker when the invocation resolved them. Each row
names the table it writes; its name opens that attempt. Log events appear as ticks
on their attempt's row, colored by level. The selected record's row is
highlighted. **Lineage graph** opens the saved table and updater topology on
demand. It is always the whole graph of the invocation, whichever attempt was
opened, and every head is marked.

**Logs** reads the whole invocation by default, in time order, with times counted
from the invocation start and each line's attempt named. **This attempt** narrows
it to the selected record. Filter by level, refresh, or load more; select a line
for its exception and structured context. Hovering a line highlights its tick on
the timeline. Hiding history does not hide logs. **All runs of this updater**
filters history to the same producer.

| Node state | Meaning |
| --- | --- |
| Pending | Planned work has not started. |
| Started · unfinished | Calculation start was recorded, but completion was not. |
| Succeeded | This invocation recorded a successful attempt. |
| Failed | This node's attempt failed. |
| Blocked | A required dependency failed before this node could calculate. |
| Skipped | The executor explicitly skipped calculation and recorded a reason. |
| Not run | The invocation ended before reaching this node. |

An unfinished invocation does not prove that its Python process is still running.
No heartbeat or scheduler is introduced. Failures
before admission do not have an execution graph. An empty successful update is
still success; it does not automatically mean the executor reported a skip.

A run that the platform stops reports its end first. The platform stops a Job run
with SIGTERM and kills it 30 seconds later, for a cancel, the Job's maximum runtime
and a node eviction alike. For the time of a run the runner handles that signal in
the main thread: the node it started ends as **Failed**, everything downstream is
**Blocked**, the invocation is closed, no further node starts, and the process exits
with status 143. An orchestrator of Job mode that a person cancels also stops the
node Job runs it started and ends their nodes, so the invocation closes
([ADR 0032, section 8](../adr/client/0032-updater-nodes-run-as-job-runs.md)). A process that gets no such signal, or cannot use it, leaves its
run **Started · unfinished** and its update held: memory exhaustion, a lost node, an
end that takes longer than the 30 seconds, a calculation that does not return to
Python in time, and a Job whose command runs the script under a shell that does not
pass the signal on.

### A run whose process stopped without reporting

The next run that needs the held update ends such a run
([ADR 0036](../adr/client/0036-a-waiting-run-ends-a-holder-whose-job-run-stopped.md)).
While it waits, it asks the platform every 30 seconds, with its own access, whether
the holder's Job run is alive. When the Job run is over and the holder has no end, the
waiting run ends it as **Failed** with the reason `process_stopped` and starts the
update itself. The API asks the platform nothing.

| Holder | What the waiting run does |
| --- | --- |
| A run of the same Job | Ends it. A Job's workload reads its own Job's runs with nothing declared |
| A run of another Job of the same repository | Ends it if the workflow file gives the waiting Job `viewer` on that Job. Otherwise waits |
| A run of another application's Job | Waits. That application's own next run ends it |
| A run with no Job run, from a laptop or a release | Does not wait. It fails at once and names the run |

A run with no Job run cannot be asked about, so nothing is waited for: the run that
needs the update fails at once with "is held by run …, which has no Job run". If that
run is alive, run again when it has ended. If its process is gone, a person ends it.

A wait for a Job run the waiting run may not read ends after 30 minutes with "was
still being updated by run … after waiting 1800 s", as before. A person then ends the
stuck run.

Ending a run by hand takes editor or owner on the updater's table.

In the Admin, open the run under **Runs**. An unfinished run shows **Completion not
recorded** with an **End as failed** action. After the confirmation the run is
**Failed** with the reason process stopped, everything downstream of it in the
invocation is **Blocked**, an invocation that ran in that process is closed, and the
updater is free.

From Python:

```python
from metatables import TimeIndexTableUpdate

update = TimeIndexTableUpdate.get(uid="<update uid>")
update.set_end_of_execution(
    table_update_run_uid="<run uid>", error_on_update=True, reason="process_stopped",
    threaded_request=False,
)
```

Do this only for a run whose process is gone. A live run that is ended this way keeps
calculating, and another run can start the same update beside it.

Every node starts only after its dependencies complete, the heads last. A failed
node blocks everything downstream of it at once, so a blocked head has no attempt.
After a failure a node still runs when a head that can still succeed needs it. A
node no remaining head needs appears as not run. With one head, the first failure
therefore stops the run.

Invocations recorded before this model are kept as they were: their head's attempt
opened first and spans its dependencies.

Table nodes are input/output context, not successful updater attempts. With
`update_tree=False` only the updaters passed run, and a producer that was not passed
appears as the table it writes. `update_only_tree=True` executes dependencies and
records every head as skipped with reason `dependencies_only`; the heads get no
attempt and are not recorded as updated.

## History stays tied to its execution

The saved graph contains the admitted dependency structure and safe labels, not
the current definitions. Running the same updater again or changing its
dependencies does not recolor or redraw an earlier execution. The existing
definition graph remains available for exploring registered inputs and consumers;
its status indicators are explicitly labeled as latest state.

Current table access applies to historical graphs and logs. Hidden or deleted
resources are omitted and the graph is marked partial. A caller sees an invocation
when they can read the table of at least one head. Its recorded outcome is
preserved even when some nodes are hidden. An invocation is deleted with the last
of its heads.

Graph records remain available after [logs expire](run-logs.md). Missing logs do
not change success or failure. Nodes that never started have no attempt logs.
History created before graph capture remains visible in **Runs** and the producer's
Historical Updates tab and displays **Historical graph unavailable**; present-day
definitions cannot reconstruct that history reliably. Such attempts belong to no
invocation, so the invocation list does not show them.

## Python and API access

```python
from metatables import TableUpdateRun

for invocation in TableUpdateRun.list_invocations(limit=25)["results"]:
    graph = TableUpdateRun.get_invocation_graph(invocation["uid"])
    print(invocation["uid"], [head["label"] for head in invocation["heads"]], graph["outcome"])
    for node in graph["nodes"]:
        if node["kind"] == "update" and node["run_uid"]:
            attempt = TableUpdateRun.get(uid=node["run_uid"])
            logs = attempt.get_logs(level="error", limit=50)
            print(node["label"], node["state"], logs.availability)
```

`GET /update-invocations/` lists invocations, each with its timing, outcome and
heads. `head_update_uid` selects the invocations an updater headed. `outcome`
accepts `unfinished`, `succeeded` or `failed`; an invocation failed when any head
is neither succeeded nor skipped. `start_time` is inclusive and `end_time`
exclusive; both must include a timezone. Filters apply before pagination, ordered
by descending start time and UID. `limit` accepts 1–500 and `offset` is nonnegative.

`GET /table-update-runs/` lists attempts with the same outcome and time filters.
`table_update_uid` selects an updater's attempts and `output_table_uid` the
attempts of the updaters that write a table. Each attempt carries `invocation_uid`,
`invocation_head`, and its updater's `updater_label` and `update_hash`. Each head of
an invocation carries `label` and `update_hash` too: the label is the updater's
class, and the hash tells two updaters of one class apart.

`GET /table-update-runs/{run_uid}/graph/` and
`GET /update-invocations/{invocation_uid}/graph/` return the same document: the
whole saved graph of the invocation, its `head_ids`, per-node attempt UIDs and
states, and visibility/availability information. The first also sets
`selected_node_id` to the opened attempt. Neither returns only the part under one
head. Graph reads query the catalog without querying a platform log store.

The first start of an invocation, whichever node it is, supplies `graph_plan` and
`admission_uid` to the existing `set-start-of-execution` action; that opens the
invocation. Every later start names it with `invocation_uid` and its own admission
UID. The API validates the declared plan against registered dependencies before
execution, derives the heads from it, and rejects conflicting admissions. It admits
a node only when its dependencies succeeded. Transport retries reuse the same
admission identity; new invocations use new identities.

Two runs of one updater never overlap. While one runs, a start of the same updater
answers HTTP 409 with `{"code": "update_execution_active", "execution_run_uid": ...}`,
naming the run that holds it. A run that needs that updater, as a dependency or as
a head, waits for a holding run that runs in a Job run to end, for up to 30 minutes,
then starts the updater again in its own graph: a dependency's data is then current,
and a head given its frame still writes it. If the holding run failed, or is still
running when the wait ends, the waiting run fails and names it. A holding run with no
Job run, from a laptop or a release, is not waited for: the run fails at once and
names it.

A start records its node as running: a node starts only when its dependencies are
done, so its calculation starts with it. The finish action records completion, and a
failed one blocks everything downstream. The end of the last node that will run
carries `"close_invocation": true` and ends the invocation, giving every node that
never started its final state. A runner that stops with nodes left sends
`PATCH /update-invocations/{invocation_uid}/close/`; only the user who started the
invocation may.

A run whose nodes execute in Job runs opens its invocation itself, because no node
start comes from the process that holds the plan. `POST /update-invocations/` takes the
`graph_plan`, the `execution_uid`, an `invocation_uid` the caller chose, so a repeated
request opens nothing twice, the caller's `job_run_uid` and a `node_runner_user_uid`.
It validates the plan as a first start does and starts no node. A node's start is then
admitted from the invocation's starter or from the user it named, with the matching
`execution_uid`; from anyone else it answers HTTP 409. No node of such a run closes the
invocation: its starter sends the close request when nothing is left to run.

### The trace that started a run

Each run and each invocation records `trace_id`, the platform trace of the request that
started the run or opened the invocation
([ADR 0034](../adr/api/0034-runs-record-their-platform-trace.md)). A run started by a
Job run, a release's request or an Agent turn carries that caller's trace. A run with no
caller trace opens its own, so all its calls share one. A node run in its own Job run
records that Job run's trace; the platform starts a run the SDK asks for in the asking
process's trace (SDK ADR 0042), so it is the orchestrator's. Runs against a local API,
and history from before revision `0020_run_trace_ids`, have none.
`GET /table-update-runs/?trace_id=...` and `GET /update-invocations/?trace_id=...` list
the runs and invocations of one trace. To read the trace itself, see
[Follow a call into the API](recovery-and-observability.md#follow-a-call-into-the-api).

A run sends one start and one end per node and nothing else for the graph. A run of
an updater with no dependencies makes four requests: it finds its update with
`get-or-create`, starts, inserts and ends. A run finds or registers each update with
one `get-or-create`, which takes the catalog lock only to create one. Admitting the
plan registers its edges where they differ from the registered ones, so a run sends no
request per edge; a new edge to another updater needs the right to operate it, and the
graph must stay acyclic. That first start takes the catalog lock. Every other start,
every end and a close lock only the invocation's row and the update's own rows, so they
wait neither for data requests nor for other runs (MetaTables #167). The last chunk of an insert carries the writer's progress
(`update_statistics`), merges it into the table's statistics and answers them, so the
run reads no statistics of its own, and a node reads none of a dependency that ran in
the same invocation. Dependency completion is awaited before
starting its consumers. Low-level start calls without a plan preserve their
existing individual-run behavior and have no captured graph.

One invocation is limited to 500 graph nodes (updaters and tables), 2,000 edges and a
1 MiB serialized snapshot, however many updaters were passed.
Oversized plans fail before calculation rather than returning truncated history.
Snapshot and state metadata use the selected catalog; log bodies remain in the
stores defined by the logging contract.

An invocation whose nodes ran in Job runs
([Run a graph in parallel](../client/run-updaters-in-parallel.md)) has the same graph.
Its `job_run_uid` is the orchestrator's Job run, and each attempt's `log_capture`
names the Job run that executed that node, whose logs are that node's logs. A node
whose Job run ended before it reported its end is `failed`; a node whose Job run never
started it is `not_run`.

Existing stores require system revisions `0018_update_invocations`, which turns every
saved graph into an invocation with one head under the same UID,
`0019_invocation_node_runner`, which adds the user an invocation names to run its
nodes, and `0020_run_trace_ids`, which renames the execution UUID `execution_uid` and
adds the platform `trace_id`. A hosted
deployment applies it before the API rolls out. Locally, restart the API with the
updated code, then apply pending migrations explicitly in Settings. Local and hosted
runtimes use the same migrations and run lifecycle.
