# ADR 0031: Several updaters run as one invocation

Status: Accepted.

Implementation status: implemented on development, in the API, the Python client and
the MetaTables Admin (its `development` branch, uncommitted). System migration
`0018_update_invocations` converts existing catalogs. Non-container tests pass on
SQLite: the API lifecycle, the runner through the real client and API, and the migration
up and down from a catalog with saved graphs. Nothing has been run on PostgreSQL,
TimescaleDB, MySQL or SQL Server. The Admin is browser-tested against mocked routes.
Hosted deployment is pending.

Owner: MetaTables API, which owns run history. The Python client's runner changes with
it, and the MetaTables Admin reads the result.

Related decisions: [ADR 0006](0006-historical-run-graphs.md) (historical run graphs,
amended here). Issues: MetaTables #156 (this request), #148 and #153 (a run waits for an
update another process holds), #154 (the requests of one run).

## Context

A run has one head. `TimeIndexTableUpdater.run()` walks the head's `dependencies()` into
a map keyed by update uid, so a dependency that two branches share runs once inside that
run. Nothing joins the graphs of two heads. A caller with several heads starts one run
per head, and every run executes the shared dependencies again. Issue #156 measured
three such runs started together: in one of them the shared update waited 104 s for the
other two runs and then ran for 35 s to find no new data.

Two things tie a run to exactly one head:

- **The runner.** `UpdateRunner` starts the head's run first, runs the dependencies
  inside it, and calculates the head last.
- **The catalog.** A run has no row of its own. `update_run_graph` is keyed by the
  head's `update_run.uid`, the "root run". That one row is the run's identity, its open
  or closed state, its actor, its duration and its outcome (ADR 0006).

So the head's `update_run` means two things: one updater's execution, and the whole run.
With several heads, no single execution can be the whole run.

## Decision

### 1. The model

A run executes one graph: the union of the dependency graphs of every updater the caller
passes, keyed by update uid. A run of one updater is the same thing with one updater
passed. There is one path, not two.

The updaters passed are only where the walk starts. After the union they are ordinary
nodes. The graph's **heads** are the nodes that no other node of the graph depends on.

```mermaid
flowchart LR
    Prices --> A["Rebalance A (head)"]
    Prices --> B["Rebalance B (head)"]
    Prices --> C["Rebalance C (head)"]
    CalX["Calendar X"] --> A
    CalX --> B
    CalY["Calendar Y"] --> C
```

`run_updaters([rebalance_a, rebalance_b, rebalance_c])` produces this graph. Today the
three runs execute nine updates, `Prices` three times. Joined, the run executes six,
each once: `Calendar X`, `Calendar Y`, `Prices`, then `A`, `B`, `C`.

Passing `prices` as well changes nothing. It is already a node, and it is not a head,
because the three rebalances depend on it.

The run gets its own row, the **invocation**. Every `update_run` row then records one
updater's execution and nothing else, the heads' included.

### 2. The catalog

A new system migration adds two tables and removes one.

**`update_invocation`** (model `UpdateInvocation`), one row per run:

| Column | Meaning |
| --- | --- |
| `uid` | The run's identity |
| `started_at`, `ended_at` | The whole run |
| `failed` | Whether any head did not succeed |
| `execution_uid`, `started_by_user_uid`, `job_run_uid` | The runner's execution UUID (named `trace_id` until [ADR 0034](0034-runs-record-their-platform-trace.md)), the actor and the optional platform job |
| `snapshot`, `node_states` | The saved graph and each node's state, moved here from `update_run_graph` |

**`update_invocation_head`** (model `UpdateInvocationHead`), one row per head:

| Column | Meaning |
| --- | --- |
| `invocation_uid`, `update_uid` | The head; together the primary key. Both cascade on delete |

The heads are also in the snapshot. They get a table so that "the runs this updater
headed" is an indexed filter applied before pagination, on every engine.

**`update_run`** keeps its columns. `root_run_uid` is renamed `invocation_uid` and
becomes a foreign key to `update_invocation`, set to null when the invocation is
deleted.

**`update_run_graph`** is dropped. It had one row per run, and the invocation is that
row now.

```mermaid
erDiagram
    update_invocation ||--|{ update_invocation_head : "has heads"
    update_invocation ||--o{ update_run : "has executions"
    update_node ||--o{ update_invocation_head : "heads"
    update_node ||--o{ update_run : "is executed by"
```

The snapshot's `root_id` becomes `head_ids`, a list, and its version becomes 2.

The migration converts each `update_run_graph` row into one invocation with one head.
The invocation takes the root run's uid, so every stored `root_run_uid` value and every
saved Admin link keeps pointing at the right run. Its timing, actor and outcome are
copied from the root run. Runs recorded before the migration keep their old meaning:
their head's `update_run` spans its dependencies.

An invocation is deleted with the last of its heads, as a graph is deleted with its root
today.

### 3. The runner

`UpdateRunner` stays the only runner. It already runs a graph; what changes is where the
graph comes from and that the head stops being special.

```python
def run_updaters(updaters, *, update_tree=True, update_only_tree=False):
    return runner.UpdateRunner(
        table_updaters=list(updaters),
        update_tree=update_tree,
        update_only_tree=update_only_tree,
    ).run()


class TimeIndexTableUpdater:
    def run(self, *, update_tree=True, update_only_tree=False, override_update_stats=None):
        return runner.UpdateRunner(
            table_updaters=[self],  # one head, same path
            update_tree=update_tree,
            update_only_tree=update_only_tree,
            override_update_stats=override_update_stats,
        ).run()
```

| Step | Today | After |
| --- | --- | --- |
| Prepare | `_pre_update_routines()` for the head | The same method, once per updater passed |
| Build the graph | `_prepare_run_graph()` calls `_get_update_map` for the head | The same method calls `_get_update_map` once per updater passed, into one `dependency_map`. The function already takes that argument and skips a uid it has seen |
| Order | `update_priority` from the head's registered tree | A topological sort of the plan's `upstream_update_uids` |
| Execute | `_start_head()` opens the head's run; `_execute_dependencies_sequentially()` runs inside it; the head calculates last | One loop over every node in order. It is today's dependency loop, and the heads are its last nodes |
| One node | `_start_update()` | Unchanged |

Three details follow from the union:

- **Order.** Each head's registered tree carries its own `update_priority`, and those
  numbers cannot order a union. The plan already lists every node's upstream uids, so
  the runner sorts it locally.
- **Drift.** The runner reads each head's registered tree today only to compare it with
  the declarations. The API makes that comparison for every node when it admits the plan
  and answers `run_plan_differs`. The runner then rebuilds the registered edges and
  retries once, which is what a node with no dependencies has done since #154. The
  per-head read goes away.

  Amended 2026-11-24 (MetaTables #162): admitting the plan registers its edges instead
  of comparing them, so `run_plan_differs` and the rebuild are gone. The plan is what
  the code declares, and the runner rebuilt the edges from it on every mismatch anyway.
  A run therefore sends no request per edge or per node to link them: it finds or
  registers each update with one `get-or-create`, which takes the catalog lock only to
  create one. A node gives each dependency that ran in the same invocation the
  statistics that dependency's start or insert answered, and reads `get-stats` only for
  a dependency it did not run.
- **Namespaces.** `run()` activates the head's `hash_namespace` for the whole run. Each
  updater carries its own, so the runner activates a node's namespace around that node's
  `dependencies()` calls.

`update_tree` and `update_only_tree` apply to the whole invocation. With
`update_only_tree` the graph's heads are skipped. With `update_tree=False` only the
updaters passed run, and an upstream producer that was not passed appears as an input
table, as today. `override_update_stats` stays an argument of `run()` only.

### 4. The API

The run keeps its two requests per node and adds none.

| Request | Today | After |
| --- | --- | --- |
| `set-start-of-execution` | `graph_plan` on the head's start, `root_run_uid` on a dependency's | `graph_plan` on the invocation's first start, whichever node that is; `invocation_uid` on every later one |
| `set-end-of-execution` | The head's end finalises the graph | `close_invocation` on the end of the last node that will run |
| `PATCH /update-invocations/{uid}/close/` | | New. Sent only when the runner stops with nodes left |

- **Admission.** `build_snapshot` keeps its checks on every node: registered edges,
  updater hash, a closed and acyclic plan, the limits, and the caller's access to every
  table. Since #162 it registers the plan's edges where they differ instead of refusing
  them: a new edge to another updater needs the right to operate it, as connecting one
  alone does, and the result must stay acyclic. It derives the heads from the plan. The checks "the plan contains its root" and
  "no unrelated updates" go: every node of a closed acyclic plan leads to a head.
- **Later starts.** `admit_dependency` becomes the admission of any node, with the same
  conditions: the invocation is open, the actor and execution UUID are the invocation's,
  the node is pending and unstarted, and its dependencies succeeded.
- **Running.** A start records its node as running, because a node now starts only when
  its dependencies are done. The `start_calculation` flag goes, and so does the
  node-state request each dependency sent: nothing sends it any more, so its route
  (`PATCH /table-update-runs/{run_uid}/node-state/`) and `TableUpdateRun.set_node_state`
  are removed.
- **One update at a time.** Unchanged: the start of a node whose update another run
  holds is refused, and the runner waits for it (#148, #153).

Reads:

- `GET /update-invocations/` lists runs for the Runs menu and replaces
  `GET /table-update-runs/?root_only=true`. Filters: `head_update_uid`, outcome and
  start time. A caller sees an invocation when they can read at least one head's table.
- `GET /update-invocations/{uid}/graph/` and `GET /table-update-runs/{run_uid}/graph/`
  return the same document. `invocation_uid`, `head_ids` and `head_update_uids` replace
  `root_run_uid`, `root_id` and `root_update_uid`. Nodes the caller cannot read are
  filtered as today.
- A run document returns `invocation_uid` instead of `root_run_uid`, and
  `invocation_head`: whether its node is a head of that invocation.
- The Python client reads these through `TableUpdateRun.list_invocations()`,
  `get_invocation_graph()` and `close_invocation()`.

### 5. Failures and results

- A failed node marks every node downstream of it `blocked`, when it ends.
- The runner then starts a node only if a head that can still succeed needs it. With one
  head, any failure blocks the head, so nothing else starts: today's behaviour. With
  several heads, the graphs of the other heads keep running.
- Closing the invocation settles what is left. A head of a dependencies-only run whose
  dependencies all succeeded is `skipped`; any other pending node is `not_run`. The
  invocation has failed when any head is neither `succeeded` nor `skipped`.
- A node whose update is held longer than the wait counts as failed for the runner. It
  never started, so the API records it and the nodes after it as `not_run`.

`run()` returns what it returns today and raises the error that stopped its head.
`run_updaters()` returns the outcome of every updater passed. When any of them did not
succeed, it raises one error after everything that could run has run; the error names
the failed updaters and carries all the outcomes.

### 6. The Admin shows the whole graph

The Admin keeps showing a run as it does today: the run summary, the invocation's
timeline, and the lineage graph with every saved update and table. An invocation of
several heads is shown as **one** graph, whichever of its runs is opened.

This needs no new graph format. The invocation's snapshot has the same shape as a run
graph today: the same node kinds, the same `depends_on`, `reads` and `writes` edges and
the same node states. A joined graph only has more nodes and more than one head.

- **The API returns the whole graph.** The graph read returns every node and edge of the
  invocation, with `selected_node_id` set to the run that was opened. Opening `Rebalance
  A`, `Rebalance C` or `Prices` returns the same six updates and their tables. It never
  returns only the part under one head. A caller without access to some tables gets the
  graph marked `partial`, as today.
- **The layout already fits.** The Admin ranks nodes by their edges
  (`layoutUpdatePipeline`), so a graph with several heads draws without change: shared
  dependencies on the left, the heads in the last column of updates. In a historical
  graph it already takes its lanes and its "This update" mark from the selected node,
  not from the root.

What changes in the Admin is each place that assumes one root:

| Place | Today | After |
| --- | --- | --- |
| Run history rows | Grouped by `root_run_uid`: the root's run, then its dependencies | Grouped by `invocation_uid`: the runs of its heads, then its dependencies indented in start order |
| Invocation title | "`<root>` invocation" | The heads' labels, shortened when there are many ("Rebalance A + 2 more") |
| A run's role | "Root attempt" or "Dependency attempt" | "Head" when its node is in `head_ids`, otherwise "Dependency" |
| "Parent execution" link | Opens the root's run | "Invocation" opens the invocation, from every run of it |
| Lineage graph | One node marked as the root | Every head marked as a head; lanes follow the selected node, or are unlabelled by position when none is selected |
| Runs list | "Root invocations only" filters runs with `root_only` | "Invocations" lists one row per invocation named by its heads, from `GET /update-invocations/`, with its head filter |

An invocation can be opened by its own uid, with no run selected
(`/runs?invocation={uid}`). That is how a head that has no run is reached: a blocked
head, or the heads of a dependencies-only run. A link saved before the migration names
a run that still exists, so it opens the same graph.

The definition graph of an updater's registered dependencies is not a run graph and does
not change.

## What changes for a run of one updater

It uses the same path, so four things differ from today:

- The head's `update_run` starts after its dependencies and lasts as long as its own
  calculation. Today it spans the dependencies.
- Another process can start the head while this invocation is still running the
  dependencies. When the invocation reaches the head, it waits for that run (#153).
- A dependencies-only run creates no run for the head and no longer records the head as
  updated. Today it sets the head's `last_update` and a successful status although
  nothing was calculated.
- Each dependency sends one request less.

A run with no dependencies still makes four requests (#154): it reads its update, starts
with the plan, inserts, and ends with `close_invocation`.

## Decisions taken

1. **The run has its own row.** Keeping the first head's `update_run` as the root was
   rejected: that run would stay open while the other heads' graphs run, so its history
   would show the whole run's duration and error, and any other process wanting that
   update would wait for all the heads.
2. **Every head is an ordinary node, in a run of one updater too.** Keeping "the head's
   run wraps its dependencies" for one head and adding a loop for several was rejected:
   it is two paths, and a head's duration would depend on which dependencies an earlier
   head had already run.
3. **Heads come from the graph, not from the list passed.** An updater that was passed
   and is also another's dependency runs once, in order, as an inner node.
4. **After a failure, a node runs only if a head that can still succeed needs it.**
   Issue #156 asks for every node not downstream of the failure to run. That would make
   a run of one head keep updating dependencies its blocked head can no longer use.
5. **No request is added for an in-process run.** The first start carries the plan and
   the last end closes the invocation. A separate open and close would add two requests
   to every run. Amended on 2026-11-24 by
   [ADR 0032](../client/0032-updater-nodes-run-as-job-runs.md): a run whose nodes
   execute in Job runs opens its invocation with `POST /update-invocations/`, because
   none of its node starts comes from the process that holds the plan.
6. **`run_updaters()` raises when an updater it was passed did not succeed.** Returning
   the outcomes without raising was rejected: a Job that forgets to read them would end
   successfully with a failed head.

## Consequences

- Several heads that share dependencies cost one execution of each shared node, and no
  run waits for its own siblings.
- Two invocations in different processes that share a node still wait for each other
  (#148, #153).
- Each node still reads its direct dependencies' statistics before it runs (#154).
- The graph limits stay at 500 nodes, 2,000 edges and 1 MiB for one invocation, where a
  node is an update or a table. That is roughly 240 heads that each write one table. A
  larger plan is refused before anything runs, and the caller passes fewer updaters per
  call.
- The "root run" disappears from the API and the documentation. This amends ADR 0006:
  the run's public identity is the invocation's uid, and a head's run no longer spans
  the run.
- There is no compatibility layer. The API, the Python client and the Admin change
  together. In the Admin the change is in `RunsPage.tsx`, `RunExplorer.tsx`,
  `UpdatePipelinePanel.tsx`, `updatePipeline.ts` and `apiContract.ts`, which read
  `root_run_uid`, `root_id` and `root_only` today. The graph component and its layout
  stay.

## Not verified

- Nothing has run against a hosted runtime, so the time a joined run saves there is not
  measured.
- How many heads real callers pass in one run is not known, so the limits above are
  arithmetic.
- The migration has run on SQLite only. The rename of `update_run.root_run_uid`, its new
  foreign key and the copy out of `update_run_graph` have not been tried on PostgreSQL,
  TimescaleDB, MySQL or SQL Server.
- The Admin was rendered in a browser against mocked routes with a graph of two heads
  and seven nodes. How readable a graph near the node limit is has not been looked at.

## Verification

Covered on SQLite by `tests/e2e/test_run_graphs.py`, `tests/e2e/test_run_updaters.py`,
`tests/e2e/test_sqlite_runtime.py`, `tests/e2e/test_one_shot_run_requests.py` and
`tests/catalog/test_migration.py`, and in the Admin by `tests/runExplorer.browser.mjs`:

- Three heads that share one dependency: the dependency has one `update_run`, every head
  runs after it, and the invocation lists three heads.
- An updater passed together with one of its consumers runs once and is not a head.
- A dependency of one head fails: that head is `blocked`, the other heads succeed,
  nothing needed only by the blocked head starts, and `run_updaters()` raises with all
  outcomes.
- A run of one updater: fail-fast as today, the same return value, and four requests
  with no dependencies.
- A dependencies-only run with two heads: both `skipped`, no `update_run` for either.
- A plan that differs from the registered edges is refused, rebuilt and admitted on the
  retry.
- The migration on a catalog with saved graphs: every old run opens under the same uid
  with the same graph and states.
- The Runs list filtered by a head, before pagination.
- In the Admin, an invocation of three heads opened from each head's run and from a
  shared dependency's run: the same full graph every time, all three heads marked, the
  opened node selected.
- In the Admin, a dependencies-only invocation opened by its uid, and a link saved
  before the migration.
