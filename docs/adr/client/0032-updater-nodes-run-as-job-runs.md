# ADR 0032: Updater nodes run in parallel as Job runs

Status: Accepted on 2026-11-24.

Implementation status: implemented on development on 2026-11-24, in the API, the Python
client, the client skill, the guides and the tutorial example. System migration
`0019_invocation_node_runner` adds the user an invocation names. Non-container tests
pass on SQLite, through the real client and API with a stand-in for the platform: the
node Job's runs execute the node entry point in the test process. No Job run has been
started on the platform, so two nodes running at the same time and a sized container
are not shown. Nothing has been run on PostgreSQL, TimescaleDB, MySQL or SQL Server.
Hosted deployment is pending. "Verification" says which checks ran.

Amended on 2026-11-25. Section 4 says how in each case:

- Issue 165: the rule that a table class is imported stays. A node now binds the class
  it imports before it checks it, because a new process has bound none. The refusal of
  a class with no import address says to declare it with a class statement.
- Issue 164: the orchestrator's check accepts an updater or a table reference in a
  typed field of a pydantic config.

Amended on 2026-11-26 (MetaTables #167): a node's start, its end and the close lock the
invocation's row, not the catalog. Nodes that end at the same time still update its
node states one after another, and they no longer wait for other runs or for data
requests. Only the request that admits a plan, which registers its edges, takes the
catalog lock.

The design was read against `development` at 94af27e in the MetaTables code, the
platform's `pod_manager` (the platform repository, `development` at c59597ff9, which
has the per-run size change and its ADR-089) and the `mainsequence` SDK 9.0.41, the
first release with the sized `run_job`, which the package now requires.

Amended on 2026-11-24 for two things that changed after the first draft: the platform
gained per-run sizes (platform issue 1297, section 6), and ADR 0031 was implemented, so a
run is now an invocation whose heads are ordinary nodes (sections 2, 4, 7 and 8).

Owner: MetaTables client, which owns the runner. The API gains one request and one
admission rule. Per-node sizes use the platform's sized Job run, which this repository
does not own and which needs `mainsequence` 9.0.41 or later.

Related decisions: [ADR 0006](../api/0006-historical-run-graphs.md) (the saved run
graph), [ADR 0029](../api/0029-roles-for-a-branchs-workloads.md) (a branch's workloads
share its table roles) and [ADR 0031](../api/0031-several-updaters-one-invocation.md)
(a run is one invocation of one joined graph, which this record builds on).

## Context

A run executes its whole graph in one process, one node at a time. The loop is
`UpdateRunner._execute_nodes`: it walks the plan in dependency order and runs each node
to its end, the heads last.

For a large graph this has two costs:

- **Time.** Nodes that do not depend on each other still wait for each other.
- **Memory and size.** Everything every node leaves in memory stays in one process, and
  that process has one size. A node that needs 64 GB forces the whole run to that size.

Running each node somewhere else needs one thing the client does not have: a way to run
**one node, by its uid, in a fresh process, as part of an existing run**. Today a node
can only be run by the process that built the whole graph in memory.

The API is already ready for it. It holds the admitted graph, refuses to start a node
whose dependencies have not succeeded, never lets two runs of one update overlap, and
locks the invocation on every start, node-state and end request, so nodes that finish
at the same time cannot overwrite each other.

## Decision

### 1. The model

A run has one **orchestrator** and its **nodes**. The orchestrator builds the plan from
code and decides what starts. A run is all one way or all the other: every node is
executed in the calling process, or every node is executed in its own **run of one fixed
Main Sequence Job**, the **node Job**. No run mixes the two.

The graph stays in MetaTables. The platform only starts containers and reports their
state. The platform's own `execution` graph is not used: it is declared in the workflow
file, holds at most 64 steps and runs when a push is deployed.

There are two modes, chosen by the caller:

| | In-process (today, the default) | Job mode |
| --- | --- | --- |
| Chosen with | `updater.run()` or `run_updaters([...])` | The same calls with `node_job="Updater node"` |
| Plan | Built from code in the calling process | The same |
| Where a node runs | In the calling process | In its own run of the node Job |
| Order | One node at a time, in dependency order | Every ready node at once, up to `max_parallel_nodes` |
| Memory | Shared by all nodes | One container per node, gone when it ends |
| Size | The calling process's | Per node (section 6) |
| Runtime | Any, local SQLite included | A hosted runtime only |

`node_job` is the name the node Job has in the workflow file (section 3). A call without
it runs in-process, as every run does today. Nothing moves to Job runs unless the caller
names a node Job.

In-process mode does not change. It stays the only mode for local development: a node
Job cannot reach a laptop's SQLite runtime, so `node_job` on a local runtime is refused
before anything starts.

In Job mode every node runs in its own Job run, the heads included. The orchestrator
calculates nothing, and no setting keeps one node in it. `override_update_stats` is a
live object given to one call and cannot reach a Job run, so a call that passes it with
`node_job` is refused before anything starts.

### 2. What the orchestrator does

The orchestrator is whatever calls `run(node_job=...)` or
`run_updaters([...], node_job=...)`: normally a Job, or a person's session against a
hosted runtime.

```mermaid
flowchart TB
    subgraph ORCH["Orchestrator: the process that calls run(node_job=...)"]
        direction TB
        O1["1. Build the plan from code:<br/>every updater instantiated, none calculated"]
        O2["2. Check that every Job node can be rebuilt"]
        O3["3. Open the invocation with the plan,<br/>naming the node Job's user"]
        O4["4. Start every ready node,<br/>up to max_parallel_nodes"]
        O5["5. Read node states and Job run states"]
        O6["6. Close the invocation"]
        O1 --> O2 --> O3 --> O4 --> O5
        O5 -- "nodes left" --> O4
        O5 -- "no node left" --> O6
    end

    API[("MetaTables API:<br/>run graph, node states,<br/>one run per update")]

    subgraph NODEJOB["Node Job: one fixed Job, one run per node"]
        direction LR
        R1["Run for Prices<br/>the Job's own size"]
        R2["Run for Calendar X<br/>the Job's own size"]
        R3["Run for Risk model<br/>cpu 16, memory 64"]
    end

    DB[("Tables")]

    O3 --> API
    O4 -- "run_job: arguments and size" --> NODEJOB
    O5 --> API
    NODEJOB -- "each run: start and end of its node" --> API
    NODEJOB -- "each run: read inputs, write output" --> DB
```

1. **Build the plan.** Unchanged: the orchestrator walks `dependencies()` from every
   updater it was given and joins the graphs. Code stays the only source of the graph.
2. **Check the nodes.** Before anything starts, the orchestrator reads every node's
   size (section 6) and checks every node for the rebuild described in section 4. A node
   that fails stops the run here.
3. **Open the invocation.** The orchestrator sends the plan and the uid of the node
   Job's workload User (section 7). In-process, the first node's start does this; in
   Job mode that start happens in a Job run, which has no plan.
4. **Start ready nodes.** A node is ready when all its dependencies succeeded. The
   in-process loop starts the next node of the order; Job mode starts every ready one,
   so one slow node no longer holds the nodes beside it. The API already enforces the
   same rule, so a node started too early is refused, not run wrongly.
   `max_parallel_nodes` defaults to `-1`, which is no limit: every ready node starts at
   once. A positive number is the most node Job runs at one time.
5. **Wait.** The orchestrator reads the run graph for node states and the node Job's
   runs for container states. It reads the graph every 5 seconds, and the Job run of a
   node that has not ended at most every 30 seconds.
6. **Close.** When no node is left to run, the orchestrator closes the invocation
   through the existing close request. In-process, the last node's end closes it; in
   Job mode no node knows it is the last.

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant A as MetaTables API
    participant P as Main Sequence platform
    participant N as Node Job runs
    O->>A: open the invocation with the plan
    par every ready node
        O->>P: run_job for Prices
        P->>N: container
        N->>A: start Prices in this run
        N->>A: end Prices
    and
        O->>P: run_job for Calendar X
        P->>N: container
        N->>A: start Calendar X in this run
        N->>A: end Calendar X
    end
    loop until no node is left
        O->>A: read the run graph
        O->>P: read the node Job's runs
    end
    O->>A: close the invocation
```

**How the orchestrator knows a node's outcome.** The orchestrator and a node never talk
to each other. Each node reports to the API, as every update does today: it starts its
execution, writes its rows, and ends its execution with or without an error. The API
turns that into the node's state in the run graph, and the orchestrator reads the run
graph.

So the outcome is **not** taken from the Job. A Job run that exits cleanly does not
prove the rows were written; the node's end, sent after the write, does. The Job run's
state answers one question only: is the container still alive?

| Node state in the API | Job run | Meaning | The orchestrator |
| --- | --- | --- | --- |
| `succeeded` or `skipped` | Any | The node is done | Starts the nodes that waited for it |
| `failed` | Any | The node reported its error | Starts no node that needs it (section 8) |
| `pending` or `running` | Queued or running | Still working | Waits |
| `running` | Ended | The container died during the calculation | Ends the node's execution as failed |
| `pending` | Ended | The container died before the node started | Counts the node as failed; there is no execution to end, and the graph records it `not_run` when the invocation closes |

The orchestrator pairs a node with its Job run through the `job_run_uid` that
`run_job` returns. The entry point also exits non-zero when its node fails, so the
platform's view of the Job run agrees with the run graph.

### 3. The node Job: one per repository, started with arguments

A repository creates its node Job once, with three pieces. Nothing is registered by
hand: the platform creates the Jobs when a push applies the workflow file, one set per
branch, so each Environment gets its own node Job on its own image.

**The workflow file** declares the node Job and gives each orchestrator `sized_runner`
on it. `runner` starts runs at the Job's own size only; `sized_runner` also chooses a
run's CPU, memory and GPUs, without changing the Job (section 6):

```yaml
resources:
  - key: updater-node                # the node Job: executes one node per run
    kind: job
    spec:
      name: Updater node
      execution_path: jobs/run_updater_node.py
      cpu_request: "1"               # the size of a node that declares none
      memory_request: "2"
      max_runtime_seconds: 3600
      automatic_redeployment:
        enabled: true
        tag_regex: null

  - key: update-rebalance            # an orchestrator: builds the plan and waits
    kind: job
    spec:
      name: Rebalance update
      execution_path: jobs/update_rebalance.py
      cpu_request: "1"
      memory_request: "2"
      max_runtime_seconds: 7200
      automatic_redeployment:
        enabled: true
        tag_regex: null
    access:
      resources:
        - key: updater-node
          policy: sized_runner       # runner is enough when no node declares a size
```

The two must be separate resources. A workflow resource cannot declare access to itself,
so a Job cannot declare the right to start its own runs.

**The node Job's script** is the same in every repository. It reads its arguments and
runs one node:

```python
# jobs/run_updater_node.py
from metatables import run_updater_node

if __name__ == "__main__":
    run_updater_node()
```

**The orchestrator's script** is the script the project already has, with Job mode
switched on:

```python
# jobs/update_rebalance.py
from metatables_project.tables import RebalanceTable
from metatables_project.updaters import Rebalance, RebalanceConfig

if __name__ == "__main__":
    Rebalance(config=RebalanceConfig(), output_table=RebalanceTable).run(
        node_job="Updater node",
        max_parallel_nodes=8,          # optional: the default, -1, is no limit
    )
```

The orchestrator finds the node Job by name on its own branch, as the API finds its
security-check Job today. It then starts one run of it per node. Two runs differ only in
what the orchestrator passes:

| Argument | Meaning |
| --- | --- |
| `--update-uid` | The node to run |
| `--invocation-uid` | The invocation it belongs to |
| `--execution-uid` | The invocation's execution UUID, so its logs join the run's ([ADR 0034](../api/0034-runs-record-their-platform-trace.md) renamed it from `--trace-id`) |
| `--output-table` | Import path of the node's table class (section 4) |
| `--argument-table` | Only for a node whose constructor takes another updater: that updater's table uid and the import path of its table class. Repeated per such updater |

This is the call the orchestrator makes for one node, with `Job.run_job` as it is in
`mainsequence` 9.0.41. The size arguments are described in section 6:

```python
node_job.run_job(
    command_args=[
        "--update-uid", "0b1f6c1e-52c4-4d0a-9d0e-6f1f4c6f0a11",
        "--invocation-uid", "7f0f2a55-6a0b-4f5e-8b55-0e2d0c9d7a42",
        "--execution-uid", "c3a4b6f0-1f1b-4a39-9a3c-5b7f6b0e1d90",
        "--output-table", "metatables_project.tables:RiskTable",
    ],
    cpu_request="16",
    memory_request="64",
)
```

The call returns `job_run_uid`. A node that declares no size is started with
`command_args` only.

### 4. What a node needs to run alone

The entry point `run_updater_node()` does five things:

1. Reads the update by uid.
2. Imports its class from the saved `table_updater_class_import_path` and rebuilds its
   constructor arguments from the saved configuration.
3. Imports the table class from `--output-table`, binds it to its registration and
   checks that it is the class of the update's output table.
4. Constructs the updater and checks that its `update_hash` is the saved one.
5. Runs it as the in-process loop runs one node today: `UpdateRunner([updater],
   update_tree=False, execution_uid=..., invocation_uid=...)`, after reading its
   direct dependencies' statistics.

Three things are missing for steps 2 and 3 today:

- **The table class is never saved.** `output_table` is removed from the configuration
  before it is stored. The orchestrator holds the live class, so it passes its import
  path as an argument. The catalog and the update hash do not change.
- **An updater or a table reference passed as a constructor argument** is saved, but the
  rebuilder has no handler for either and returns a plain dict. The handlers are added:
  an updater is rebuilt from its own saved configuration, found by its `update_hash`.
- **Typed arguments outside the pydantic config** come back as their saved form: a date
  as text, an Enum as its value. The hash check cannot see this, because the text hashes
  the same. The orchestrator's check in step 2 of section 2 catches it: it rebuilds each
  node's arguments from their saved form and compares them with the live ones.

The check builds nothing and makes no request. Where a saved form names an updater, a
table reference or a table class, the check uses the live value with that identity: the
update hash or the table uid. A pydantic model is therefore rebuilt with real values,
and a field typed as an updater or a table reference accepts them. A saved form that
names what no live argument holds is refused.

An updater built the documented way, with one pydantic config and its dependencies
created inside the class, already rebuilds unchanged.

Two things follow from rebuilding in another process:

- **The classes must be importable.** The node Job run imports the updater and its
  table class by path, so a node runs the same classes as the orchestrator, with their
  columns and class methods. A class defined in the script that is run, or inside a
  function, is refused by the orchestrator's check. So is a table class that a function
  returns: Python gives a class its import address where a `class` statement is written,
  and a class made by a call has none, whatever name it is given. A library that offers
  one table per configuration lets its users declare each table with a class statement.
  The rule covers a node's output table, the table of an updater passed as an argument
  and a table class held in a config.
- **A new process has bound no table class.** A class is bound to its registration when
  an updater is constructed with it. The node binds the class it imports before it
  checks that it is the update's table.
- **The saved configuration must be the live one.** An update keeps the configuration
  it was first registered with, and a field outside the hash can differ since then. The
  orchestrator writes the live configuration to the update before it opens the
  invocation, so a node rebuilds what the orchestrator holds. Code wins, as it does for
  the graph.

The code is `metatables.updaters.job_mode`: `node_arguments` is the orchestrator's
check, `rebuild_updater` the node's rebuild and `run_updater_node` the entry point.

### 5. Memory that nodes share today

In one process, nodes can share memory, on purpose or by accident:

- The object that was run is sometimes the same object a later node holds as its
  dependency. The first instance found for a uid is the one that runs.
- Module-level state: caches, clients, class attributes.
- Attributes set on an updater after it was constructed.
- The statistics the runner sets on a node's direct dependencies before it runs.

In a Job run none of this exists. A node has its saved configuration, its code, what it
reads from the API and the tables.

- **Rule.** A node reads another node's result only from that node's table.
- **Statistics** are read from the API by the entry point, as the loop reads them today.
- **Constructor arguments** are verified before the run starts (section 4).
- **Everything else cannot be detected.** An updater that depends on it cannot be part
  of a run in Job mode. It is changed to read what it needs from a table, or its graph
  keeps running in-process, without `node_job`.

There is no setting that keeps one node in the orchestrator. A graph runs whole in Job
runs or whole in one process.

### 6. A node's resources are attributes of its Job run

There is one node Job. A node that needs more is **not** given another Job: its size is
passed to the platform as attributes of that node's run, and the run's container is
built from them. A repository with one node that needs `memory_request` 64 and a hundred
small ones still declares one node Job.

**Where a node declares its size.** In code, on the updater, with one hook. The hook
declares a size and nothing else. It is outside the configuration hash, so changing a
node's size never changes its uid. It is a method, so the size can follow the
configuration:

```python
class RiskModel(TimeIndexTableUpdater):
    def node_resources(self) -> NodeResources:
        return NodeResources(cpu_request="16", memory_request="64")


class Prices(TimeIndexTableUpdater):
    def node_resources(self) -> NodeResources:
        if len(self.config.symbols) > 5000:
            return NodeResources(cpu_request="4", memory_request="16")
        return NodeResources()          # the node Job's own size
```

**What a node can declare.** The four fields the platform accepts for one run, with the
platform's rules:

| Field | Unit and range |
| --- | --- |
| `cpu_request` | vCPU, from 0.25 to 30, with at most two decimal places |
| `memory_request` | GiB, from 0.5 to 110, and from 1 to 6.5 times the CPU |
| `gpu_request`, `gpu_type` | 1 to 8 GPUs, of a type the node Job's cluster offers. Only GCP clusters offer one today |

- **What a node leaves out takes the node Job's own value.** The size declared in the
  workflow file is the size of every node that declares nothing.
- **The platform checks the resulting set**, the node's fields over the node Job's. So
  memory follows CPU: 64 GiB needs at least 10 vCPU, and the example above asks for 16.
  A request for 64 GiB on 8 vCPU is refused.
- **Memory alone goes only as far as 6.5 times the node Job's CPU.** On the node Job of
  section 3, with 1 vCPU, that is 6.5 GiB. A node that needs more names both.
- **Values are plain decimal numbers**, not Kubernetes quantities such as `500m` or
  `1Gi`.
- **Spot capacity is not a choice.** The platform no longer offers it.
- **30 vCPU, 110 GiB and 8 GPUs are the largest Job node.** The platform sets no lower
  limit per Job, and no quota: a node is charged at the size it asks for.
- **The time limit is not per node.** `max_runtime_seconds` stays a setting of the node
  Job, one value for every node. It also counts the time a run waits for a large
  machine.

`NodeResources` repeats none of these rules. The platform checks the values when the
run is started, and a refused size starts no run (section 8).

**How it reaches the container.**

| Step | Who | What |
| --- | --- | --- |
| 1 | The orchestrator | Calls `node_resources()` on every live updater before the invocation opens (step 2 of section 2) |
| 2 | The orchestrator | Passes a node's fields to `Job.run_job` beside `command_args` when the node is ready (the call in section 3) |
| 3 | The platform | Checks them, saves them on that Job run and builds its container from the run |

Three nodes of one graph, all through the one node Job declared in section 3:

| Node | `node_resources()` returns | Its Job run gets |
| --- | --- | --- |
| Calendar X | Nothing: the default | `cpu_request` 1, `memory_request` 2, from the node Job |
| Prices, with 8000 symbols | `cpu_request="4", memory_request="16"` | `cpu_request` 4, `memory_request` 16 |
| Risk model | `cpu_request="16", memory_request="64"` | `cpu_request` 16, `memory_request` 64 |

The hook is ignored in in-process mode, where every node has the calling process's size.

**Access.** Naming a size needs the node Job's `run_sized` action. The policies
`sized_runner`, `editor` and `owner` hold it; `runner` does not. So the orchestrator's
workload gets `sized_runner` on the node Job in the workflow file (section 3). An
orchestrator with only `runner` can still run a graph whose nodes declare no size.

A workflow file may declare it: an `access` entry accepts any policy of the Job type
that a workload can hold, and `sized_runner` is one. The node Job is declared on the
same branch, so the grant needs no person's authority.

**What the platform provides.** The first draft of this record found that a manual Job
run could not have its own size, and asked for three changes in
platform issue 1297.
The issue was closed as completed on 2026-11-24, as the platform's ADR-089:

| Piece | State on 2026-11-24 |
| --- | --- |
| The run action accepts the four fields for one run and checks the resulting set | On the platform's `development` (26338b1fd), read. Tested by the platform with the Kubernetes API mocked |
| The pod is built from the run's fields, not the Job's, for every kind of run | On the platform's `development` (f81fb00be), read. Tested the same way |
| `Job.run_job` takes the four fields | Released in `mainsequence` 9.0.41, read |

Two things differ from what the first draft asked for: `spot` is not accepted, and a
sized run needs its own action and policy.

Job mode therefore needs `mainsequence` 9.0.41 or later. The package's SDK floor moves
there with the implementation, and no path is kept for an older SDK.

### 7. Two API changes

Both follow from one fact: in Job mode the process that holds the plan does not start
the nodes.

- **The orchestrator opens the invocation.** Today the first node's start carries the
  plan and opens the invocation. A node Job run has no plan, and a plan does not fit in
  its arguments. A new request, `POST /update-invocations/`, opens an invocation from a
  plan and starts no node. It takes what the first start sends today: the plan, the
  execution UUID and the caller's Job run uid. It also takes the invocation's uid,
  which the caller chooses, so a repeated request opens nothing twice. In-process runs
  keep opening theirs with the first start.
- **The invocation names the user that may run its nodes.** A node's start is admitted
  today only when its caller is the user who started the invocation. The orchestrator
  and the node Job are different workloads, so they are different users. The opening
  request names one more user: the node Job's workload User, which the platform exposes
  as `Job.workload_user_uid`. It is saved on the invocation as `node_runner_user_uid`,
  a column added by system migration `0019_invocation_node_runner`. A node's start is admitted when its caller is the invocation's
  starter or that named user, and the execution UUID matches.

Closing needs no change. The orchestrator started the invocation, and the existing
close request is for its starter.

Nothing else is relaxed. The caller still needs `tables.operate_updaters` on the node's
table and read access to its inputs. Both Jobs are workloads of the same branch, so both
hold the roles that branch's migrations declare (ADR 0029).

### 8. Failures

- **A node fails.** As in-process (ADR 0031): the API blocks everything downstream of it
  at once, the orchestrator starts no node that only the stopped heads need, and the
  other heads still run. Running nodes are left to end, and the orchestrator then closes
  the invocation.
- **A container dies** before the node reports its end, for example for memory. The
  orchestrator sees the Job run ended while the node is still running, and ends that
  node's execution as failed through the existing end-of-execution request.
- **The platform refuses a node's run.** Its size breaks a rule of section 6, or the
  orchestrator lacks `sized_runner`. No Job run starts. The orchestrator counts the node
  as failed and reports the node with the platform's errors by field, or the missing
  policy and where to declare it.
- **A Job run cannot start**, for example because the node Job's image is not ready.
  The orchestrator checks the image before opening the invocation.
- **The orchestrator stops** before the run ends. The Job runs already started finish
  their nodes, nothing more is started, and the invocation stays unfinished. Its
  starter closes it with the existing close request once no node is running.
- **A person cancels the orchestrator** (amended 2026-12-01,
  [MetaTables#175](https://github.com/mainsequence-projects/MetaTables/issues/175)).
  The run then ends together. The platform records `ABORTED` for a cancel only, so when
  the stop signal arrives the orchestrator reads its own Job run. If it is `ABORTED`,
  the orchestrator stops every node Job run still going with the SDK's
  `JobRun.abort_by_uid`, ends the nodes that were running as failed with the reason
  `process_stopped`, and closes the invocation.
    - It needs nothing new. Stopping a run takes `jobs.abort` on the node Job, which
      `runner` and `sized_runner` include, and a Job's workload reads its own Job run.
    - A stop for the maximum runtime, or an eviction, is not a cancel: the nodes are
      left to finish, as above.
    - The platform kills the orchestrator 30 seconds after the signal. The node Job
      runs are stopped at the same time, and each request has 8 seconds.
    - A node Job run that could not be stopped keeps its node, and the invocation
      stays unfinished for it.
    - It needs `mainsequence` 9.0.49, the first SDK with the call.
- **Another process holds a node's update.** The entry point waits for it, as a
  dependency does today (#148).

### 9. Documentation and the client skill

Job mode works only when a project declares the right Jobs and its updaters can be
rebuilt. MetaTables creates and places none of it in code, so the documentation and the
client skill are how a project gets it right. They are part of this decision: it is not
implemented until both ship with the code.

Two kinds of reader need different things:

| Reader | What they must be told |
| --- | --- |
| A project that runs updaters | Declare one node Job per repository and its two-line script. Give each orchestrator Job `sized_runner` on it. Call `run()` or `run_updaters()` in Job mode. Every branch gets its own node Job, in its own Environment, on its own image |
| A library whose updaters other projects run | Write updaters that rebuild from their saved configuration (section 4). Declare a size within the platform's rules through `node_resources()` (section 6). Read another node's result only from its table, and keep nothing in memory that another node needs (section 5). The library declares no Job: the project that runs it does, and its image must contain the library |

Where it is written:

- **Client skill.** `metatables-time-index-table-updates` gains both parts. Its scope
  excludes scheduling today; it now covers the node Job a parallel run needs, and no
  other scheduling. The skill ships as package data, so a library or a project receives
  it with the release that has the feature.
- **Guide.** A new page under `docs/client/`, "Run a graph in parallel", with the
  complete workflow file, the script, the call and a sized node.
- **Building an updater.** `docs/client/build-an-updater.md` states the rebuild rules
  and the size hook, because they apply when the updater is written, before anyone
  runs it in a Job.
- **Concepts and operations.** `docs/concepts/runs-and-execution-graphs.md` describes
  the orchestrator and the two modes. `docs/operations/run-history.md` says how a node's
  Job run and its logs are found from the run graph.
- **Errors.** Every refusal in this record names what to fix: the node and the argument
  that does not rebuild, the missing node Job, the missing `sized_runner` access, the
  size the platform refused.

## Decisions taken

1. **A Job run per node, not a subprocess.** Subprocesses share one container's limits,
   so they cannot give one node more memory than another.
2. **One fixed Job with arguments, not a Job per node or per size.** A Job per size
   means editing the workflow file to add a heavy node, and one more workload User per
   size. It was the fallback while the run action could not take a size; the platform
   now takes one per run (section 6), so it is not needed.
3. **The node is rebuilt from its saved configuration.** Running the head's script again
   in every node and picking one node from the graph was rejected: every node would
   instantiate and register the whole graph, which is the memory this record removes,
   and the requests would grow with the square of the graph.
4. **The graph is not delegated to the platform.** The catalog's graph can drift from
   the code, and code wins. The platform's execution graph is static and runs on push.
5. **The invocation names the user that may execute its nodes.** "Any workload of the
   same branch" was rejected: it needs a platform lookup on every start and does not
   cover a person starting a run from a session.
6. **Job mode is opt-in.** Making it the only path was rejected: local development has
   no Jobs, and a breakpoint in a dependency needs one process.
7. **A size is checked by the platform when its node starts.** A size the platform
   refuses can therefore be found late in a long run. Accepted by the owner on
   2026-11-24. Asking the platform for a check that starts nothing was set aside, and
   MetaTables keeps no copy of the platform's rules.
8. **A request opens the invocation in Job mode.** ADR 0031 added no request: the first
   node's start carries the plan. Job mode adds one, accepted by the owner on
   2026-11-24, because no node start comes from the process that holds the plan
   (section 7). Two alternatives were set aside. Running the first node in the
   orchestrator would size the orchestrator for whichever node comes first, and its
   start would still need a field for the node Job's user. Storing the plan where the
   first node could read it adds a storage path to avoid a route.
9. **`max_parallel_nodes` defaults to `-1`, no limit.** Decided by the owner on
   2026-11-24. A run that needs a limit sets a positive number.
10. **`run()` takes the node Job's name.** Decided by the owner on 2026-11-24. The name
    is the one identifier the repository's author writes, in the workflow file, and it
    is the same on every branch; a Job's uid differs per branch and is not known when
    the code is written. The SDK lists Jobs within the branch the process runs on, so
    the name finds that branch's node Job, on that branch's image. Exactly one Job must
    match, or the run is refused before the invocation opens. A name fixed by the
    package, with a plain switch, was rejected: the time limit and the default size
    belong to the Job, so a repository may need a second node Job. Without `node_job` a
    call runs in-process, as today.
11. **A run is whole: every node in a Job run, or every node in one process.** Decided
    by the owner on 2026-11-24. A setting that kept one node in the orchestrator,
    `in_orchestrator=True` in the earlier drafts, was rejected as configuration nobody
    needs: it made a third way to run, and it kept the orchestrator large. An updater
    that depends on memory shared with another node runs in-process, with its whole
    graph, until it reads what it needs from a table.

## Relation to ADR 0031

The first draft of this record was written before ADR 0031, when the head's execution
was the run and the head was calculated by the process that built the plan. ADR 0031 is
now implemented on `development`: a run is an invocation with its own row, and every
head is an ordinary node of one loop. This record builds on it:

- The heads run in Job runs like any other node, so the orchestrator only waits and can
  be small.
- Several updaters run in Job mode through `run_updaters([...], node_job=...)`, and a
  failed node stops only the heads that need it.
- The named user of section 7 is stored on the invocation.
- ADR 0031 added no request. Job mode adds one, to open an invocation without starting
  a node (decision 8). ADR 0031 is amended with this implementation: in-process runs
  still add none.

## Consequences

- The orchestrator still instantiates every updater to build the plan, because uids
  come from code. Only the calculations leave its memory.
- A Job-mode call returns no frame: `run()` returns `(False, None)` and an outcome has
  no `result`. What a node wrote stays in its Job run and its table.
- The package requires `mainsequence` 9.0.41 or later.
- A size the platform refuses is found when that node is started, not before the run.
- The platform limits neither the runs of one Job at once nor what a `sized_runner` may
  ask for below its maximum. `max_parallel_nodes` and the sizes in code are the only
  limits on what a run costs. With the default of no limit, a run starts as many Job
  runs at once as it has ready nodes, up to the 500 nodes a plan may hold.
- Every node shares the node Job's `max_runtime_seconds`, so it is set for the slowest
  node.
- The orchestrator idles while nodes run, and is billed for it.
- Each Job node adds one container start, and the orchestrator adds one request per
  node plus its polling reads.
- A run's nodes appear as runs of one Job. Their logs are captured as any Job run's are,
  through the `JOB_RUN_UID` each node already sends with its start.
- A project must declare its node Job before its first run in Job mode, and a library's
  updaters must meet the rebuild rules. Both depend on the skill and the guide of
  section 9, not on code.

## Not verified

- That one Job may have several runs at once. The run action and `create_job_run` hold
  no guard against it, and the platform's ADR-089 says there is no limit on concurrent
  runs, but no two runs were started to confirm.
- How long a Job run takes to start. Every node pays it, so it decides whether a graph
  of many small nodes is faster in Job mode or in-process.
- A sized run on a real cluster. The platform's code and ADR-089 were read, and its
  tests mock the Kubernetes API. ADR-089 lists as not run: two sized runs on a real
  cluster, and a GPU run on GKE under the sandbox its Job pods use (platform issue 1298).
- That the change is deployed on the hosted platform. ADR-089 records its migrations
  only on the development database.
- A workflow file with `policy: sized_runner` applied by a push. The validation that
  accepts it was read, not run.
- How the node Job is found when the orchestrator is a person's session and not a Job.
  The SDK scopes a Job listing to the branch of the running process; what it uses for a
  session outside a Job was not read.
- That every updater in use rebuilds from its saved configuration. Only the code that
  saves and rebuilds arguments was read.
- Whether a `hash_excluded` field keeps its first saved value when a later run passes
  another.

## Open for review

Nothing is open. Settled on 2026-11-24:

- ADR 0031 is implemented, so this record lands on top of it.
- The platform takes a size per run, so no Job per size is needed (decision 2).
- A refused size found when its node starts is accepted (decision 7).
- The request that opens an invocation is accepted (decision 8).
- `max_parallel_nodes` defaults to no limit (decision 9).
- `run()` takes the node Job's name (decision 10).
- A run is whole: every node in a Job run, or every node in one process (decision 11).

## Verification

Run on 2026-11-24 on SQLite, without containers:
`tests/e2e/test_job_mode.py` (the client and the API are real, the platform is a
stand-in whose Job runs execute the node entry point in the test process) and
`tests/e2e/test_run_graphs.py` (the API alone, with three different users).

| Check below | State |
| --- | --- |
| The tutorial's two heads in Job mode: four Job runs, the prices first, the volatility after the returns, the same saved graph, and the same graph in-process afterwards | Ran |
| A failing node only one head needs | Ran |
| A node's size reaches `run_job`, and a node with none sends none | Ran, up to the call. What the Job run reports was not read: no Job run was started |
| A size the platform refuses, and an orchestrator with only `runner` | Ran with the SDK's errors raised by the stand-in |
| Memory alone, 4 GiB and 16 GiB on a node Job of 1 vCPU | Not run: it is the platform's rule |
| A date outside the config, `override_update_stats`, a local runtime | Ran |
| An updater passed as a constructor argument is rebuilt in the node from `--argument-table` | Ran |
| A table class that a function returns, as an output table, in a config and as the table of an updater passed as an argument: refused before anything starts, and the same updater runs in one process | Ran |
| An import path that names another table's class | Ran |
| Every node starts with no table class bound to its registration | Ran with the stand-in, which clears the bindings; not in a real new process |
| An updater and a table reference in a typed field of the updater's config and of a model nested in it: the check passes, the node rebuilds the same updater, and the class of a held updater's table is sent | Ran |
| The saved configuration is rewritten only when it differs from the live one | Ran |
| A Job run that ends before its node started, and one killed during the calculation | Ran |
| A cancelled orchestrator stops its node Job run, ends its node and closes the invocation; one stopped for another reason, or with no Job run of its own, leaves its node running; a node Job run that cannot be stopped keeps its node | Ran with the stand-in. No hosted orchestrator was cancelled |
| A node start from a user that is neither the starter nor the named one | Ran on the API |
| Two executions that overlap in time | Not run: the stand-in's Job runs end before the next one starts |
| Every node's execution carries the uid of a node Job run | Not run: a local API records no Job run uid |
| A repository or a library that follows only the skill and the guide | Not run |

The checks:

- A graph with two independent dependencies in Job mode: both have executions that
  overlap in time, the head runs after both in its own Job run, and the saved graph is
  the same as in-process.
- The same graph in-process: unchanged, with the same requests as today.
- Two heads through `run_updaters([...], node_job=...)` with a failing node only one of
  them needs: the other head succeeds and the invocation ends failed.
- A node that declares `cpu_request` 16 and `memory_request` 64: its Job run reports
  those values, a node that declares none reports the node Job's, and the node Job is
  unchanged.
- A node that declares 64 GiB on 8 vCPU: no Job run starts, and the error names the node
  and the platform's field errors.
- An orchestrator with only `runner` and one sized node: the error names `sized_runner`
  and the workflow file.
- On the node Job of 1 vCPU and 2 GiB, a node that declares only `memory_request` 4 runs
  with 1 vCPU and 4 GiB, and a node that declares only `memory_request` 16 is refused by
  the platform.
- A node whose constructor takes a date outside its config: the run is refused before
  admission and names the node and the argument.
- In Job mode no node is executed by the orchestrator: every node's execution carries
  the uid of a node Job run.
- A call with `node_job` and `override_update_stats` is refused before anything starts.
- A node Job run killed during its calculation: the node ends `failed`, the head is
  `blocked`, and the run ends.
- A node start from a user that is neither the invocation's starter nor the named one is
  refused.
- `node_job` on a local runtime is refused before anything starts.
- A new repository that follows only the client skill and the guide ends with a run in
  Job mode that succeeds, with no step taken from this record.
- A library's updater, written from the skill alone, runs as a node of another
  project's graph.
