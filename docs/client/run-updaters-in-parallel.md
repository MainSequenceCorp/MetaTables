# Run a graph in parallel

By default a run executes its whole graph in the calling process, one updater at a
time. On a hosted runtime the same call can execute every updater in its own run of one
Main Sequence Job, so updaters that do not depend on each other run at the same time
and each one gets its own container and its own size
([ADR 0032](../adr/client/0032-updater-nodes-run-as-job-runs.md)).

| | In-process (the default) | Job mode |
| --- | --- | --- |
| Chosen with | `updater.run()` or `run_updaters([...])` | The same calls with `node_job="..."` |
| Where an updater runs | In the calling process | In its own run of the node Job |
| Order | One at a time, in dependency order | Every ready updater at once |
| Size | The calling process's | Per updater |
| Runtime | Any, local included | A hosted runtime only |

A run is whole: every updater in a Job run, or every updater in one process. Nothing
moves to Job runs unless the call names a node Job.

## Declare the two Jobs

A repository declares one **node Job**, whose runs execute the updaters, and gives each
Job that starts a run, an **orchestrator**, access to it. Both are created when the
workflow file is applied by a push, one set per branch.

```yaml
resources:
  - key: updater-node              # the node Job: one run executes one updater
    kind: job
    spec:
      name: Updater node
      execution_path: jobs/run_updater_node.py
      cpu_request: "1"             # the size of every updater that declares none
      memory_request: "2"
      max_runtime_seconds: 3600    # one limit for every updater: set it for the slowest
      automatic_redeployment:
        enabled: true
        tag_regex: null

  - key: update-market             # an orchestrator: builds the plan and waits
    kind: job
    spec:
      name: Market update
      execution_path: jobs/update_market.py
      cpu_request: "1"
      memory_request: "2"
      max_runtime_seconds: 7200
      automatic_redeployment:
        enabled: true
        tag_regex: null
    access:
      resources:
        - key: updater-node
          policy: sized_runner     # runner is enough when no updater declares a size
```

The two are separate resources because a workflow resource cannot declare access to
itself.

The node Job's script is the same in every repository:

```python
# jobs/run_updater_node.py
from metatables import run_updater_node

if __name__ == "__main__":
    run_updater_node()
```

The orchestrator's script is the script the project already has, with the node Job's
name:

```python
# jobs/update_market.py
from metatables import run_updaters
from my_project.updaters import build_average, build_volatility

if __name__ == "__main__":
    run_updaters([build_volatility(), build_average()], node_job="Updater node")
```

`node_job` is the `spec.name` of the node Job. It is found on the branch the process
runs on, so each branch starts its own node Job, on its own image. The run is refused
before anything starts when no Job, or more than one, has that name, or when its image
is not ready.

## What happens in a run

1. The orchestrator builds the plan from code, as an in-process run does.
2. It checks that every updater can be rebuilt in another process (below).
3. It opens the invocation and starts one run of the node Job for every updater whose
   dependencies succeeded. `max_parallel_nodes` limits how many run at one time; the
   default, `-1`, is no limit.
4. Each Job run rebuilds its updater from the saved configuration, executes it, and
   reports its start and its end to the API, as every update does.
5. The orchestrator reads the invocation's graph, starts what became ready, and closes
   the invocation when nothing is left.

The outcome of an updater comes from what it reported to the API, never from the state
of its Job run. A Job run that ends before its updater reported its end fails that
updater. A node's Job run that the platform stops (a cancel, its maximum runtime, a
node eviction) reports its updater as failed itself before it exits. A failed updater
stops only the heads that need it, as in-process.

When a person cancels the orchestrator's Job run, the whole run ends: the orchestrator
stops the Job runs it started, ends their updaters as failed and closes the invocation.
It needs nothing declared beyond the `runner` or `sized_runner` it already has on the
node Job.

If the orchestrator stops for another reason before the run ends (its maximum runtime,
a node eviction, memory exhaustion), the Job runs it started finish their updaters,
nothing more starts, and the invocation stays unfinished. Its starter ends it with
`TableUpdateRun.close_invocation(invocation_uid)` once no updater is running.

A Job-mode call returns no frame: `updater.run(node_job=...)` returns `(False, None)`,
and an `UpdaterOutcome` has no `result`. Read the table instead.

## Write updaters that can be rebuilt

A node Job run receives the uid of its update and builds the updater from the saved
configuration. An updater written the documented way, with one pydantic config and its
dependencies created inside the class, rebuilds unchanged. The orchestrator checks every
updater before anything starts and names the updater and the argument that fails.

| Rule | Why |
| --- | --- |
| Declare the updater and its table class with a `class` statement at the top level of a module of the repository | The node Job run imports them by path and runs the same classes, with their columns and class methods. A class defined in the script that is run, or returned by a function, has no import address |
| Put typed values in the pydantic config | A date, an Enum or a time passed as a separate constructor argument is saved as text and would come back as text |
| Read another updater's result only from its table | A Job run shares no memory with any other: no module-level cache, no attribute set after construction |
| Do not pass `override_update_stats` with `node_job` | It is a live object and cannot reach a Job run |

An updater that depends on memory shared with another updater cannot run in Job mode.
Change it to read what it needs from a table, or keep running its graph in-process.

## Give an updater its own size

Every updater runs in the node Job's own size unless it declares another:

```python
from metatables import NodeResources, TimeIndexTableUpdater


class RiskModel(TimeIndexTableUpdater):
    def node_resources(self) -> NodeResources:
        return NodeResources(cpu_request="16", memory_request="64")
```

The size is outside the configuration hash, so changing it never changes the update.
The platform checks it when that updater's Job run is started:

| Field | Unit and range |
| --- | --- |
| `cpu_request` | vCPU, from 0.25 to 30, with at most two decimal places |
| `memory_request` | GiB, from 0.5 to 110, and from 1 to 6.5 times the CPU |
| `gpu_request`, `gpu_type` | 1 to 8 GPUs, of a type the node Job's cluster offers |

- A field left out takes the node Job's value, and the resulting set is checked. On a
  node Job of 1 vCPU, memory alone can go only to 6.5 GiB; a larger updater names both.
- Values are plain decimal numbers, not Kubernetes quantities such as `500m` or `1Gi`.
- A refused size starts no Job run: that updater fails, and the error holds the
  platform's reasons by field. It is found when the updater is started, not before the
  run.
- An orchestrator that declares only `policy: runner` cannot start a sized run. The
  error names `sized_runner`.

`node_resources()` is ignored in an in-process run.

## What is needed

- A hosted runtime. `node_job` is refused on a local runtime, where a Job run could not
  reach the API.
- `mainsequence` 9.0.41 or later, which this package requires.
- The orchestrator and the node Job on the same branch, so both hold the table roles
  that branch's migrations declare.

## Try it

The tutorial's two-head graph runs this way once its node Job is deployed. See
[the tutorial files](../examples/tutorial/README.md).

```bash
python -m metatables.examples.tutorial update --root together --node-job "Updater node"
```
