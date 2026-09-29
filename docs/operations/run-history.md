# Run history and execution graphs

Each invocation of a Python updater records a root update run and a saved graph
of its executable dependencies and table inputs. Main Sequence Jobs owns
scheduling. MetaTables records what happened when the updater ran, whether called
from a job or a local Python process.

## Find an execution

In Admin, open **Runs**. Each row is a separate invocation, including multiple
runs of the same updater on the same day. Filter by root updater, outcome or
start-time interval, then open a row to see that execution's graph. The URL keeps
the selected run and node. Refresh reads that same invocation.

The run header shows its overall result and total duration, including dependency
execution. Select an updater node to inspect its calculation timestamps, recorded
state, reason and exact attempt logs. **Other runs of this updater** opens the
history filtered to the same producer. Historical-update rows on a producer also
open their graph and select the corresponding node.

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
No heartbeat, automatic failure detector or scheduler is introduced. Failures
before admission do not have an execution graph. An empty successful update is
still success; it does not automatically mean the executor reported a skip.

The root update run starts before its dependencies. Its graph node's calculation
starts only after those dependencies complete. A failed dependency can therefore
leave a failed invocation with a blocked root node and no root calculation time.
Independent pending nodes left behind by fail-fast execution appear as not run.

Table nodes are input/output context, not successful updater attempts. Dependency
execution disabled through `update_tree=False` captures only the root updater's
attempt and its input context. `update_only_tree=True` executes dependencies and
records the root calculation as skipped with reason `dependencies_only`.

## History stays tied to its execution

The saved graph contains the admitted dependency structure and safe labels, not
the current definitions. Running the same updater again or changing its
dependencies does not recolor or redraw an earlier execution. The existing
definition graph remains available for exploring registered inputs and consumers;
its status indicators are explicitly labeled as latest state.

Current table access applies to historical graphs and logs. Hidden or deleted
resources are omitted and the graph is marked partial. The permitted root's
recorded outcome is preserved even when some dependency nodes are hidden.

Graph records remain available after [logs expire](run-logs.md). Missing logs do
not change success or failure. Nodes that never started have no attempt logs.
History created before graph capture remains in the producer's Historical Updates
tab and displays **Historical graph unavailable**; present-day definitions cannot
reconstruct that history reliably.

## Python and API access

```python
from metatables import TableUpdateRun

for run in TableUpdateRun.filter(root_only=True, limit=25):
    graph = run.get_graph()
    print(run.uid, graph["outcome"])
    for node in graph["nodes"]:
        if node["kind"] == "update" and node["run_uid"]:
            attempt = TableUpdateRun.get(uid=node["run_uid"])
            logs = attempt.get_logs(level="error", limit=50)
            print(node["label"], node["state"], logs.availability)
```

`GET /table-update-runs/?root_only=true` lists root invocations. The existing
`table_update_uid` filter selects the root updater. `outcome` accepts `unfinished`,
`succeeded` or `failed`. `start_time` is inclusive and `end_time` exclusive; both
must include a timezone. Filters apply before pagination, ordered by descending
start time and UID. `limit` accepts 1–500 and `offset` is nonnegative.

`GET /table-update-runs/{run_uid}/graph/` accepts either a root or dependency run
and resolves the saved root graph. It returns the root identity, selected node,
saved topology, per-node attempt UIDs and states, and visibility/availability
information. Graph reads query the catalog without querying a platform log store.

The runner supplies `graph_plan` and `admission_uid` to the existing
`set-start-of-execution` action. Dependencies use `root_run_uid` and their own
admission UID. The API validates the declared plan against registered dependencies
before execution and rejects conflicting admissions. Transport retries reuse the
same admission identity; new invocations use new identities.

The runner reports calculation start or explicit skip through
`PATCH /table-update-runs/{run_uid}/node-state/`; the existing finish action records
completion and finalizes node outcomes. Dependency completion is awaited before
starting its consumers. Low-level start calls without a plan preserve their
existing individual-run behavior and have no captured graph.

Plans are limited to 500 graph nodes, 2,000 edges and a 1 MiB serialized snapshot.
Oversized plans fail before calculation rather than returning truncated history.
Snapshot and state metadata use the selected catalog; log bodies remain in the
stores defined by the logging contract.

Existing stores require system revision `0004_historical_run_graphs`. Restart the
API with the updated code, then apply pending migrations explicitly in Settings.
Local and hosted runtimes use the same migration and run lifecycle.
