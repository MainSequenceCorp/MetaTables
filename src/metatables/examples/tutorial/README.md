# MetaTables market tutorial

Follow the [walkthrough](../../../../docs/client/tutorial.md) from the repository root.
It illustrates an instrument table and four time-index tables: recorded prices,
daily returns, five-session rolling volatility, and a five-session moving average. Seed instruments, invoke a
selected root updater, and read its published output.
All table, migration, updater, and reader operations import the `metatables` library.

| File | Purpose |
| --- | --- |
| [tables.py](tables.py) | Asset, daily adjusted close, daily return, rolling volatility, and moving average contracts. |
| [migrations/](migrations/__init__.py) | Provider, selected models, and additive Alembic revisions. |
| [frames.py](frames.py) | Pure fixture loading, per-symbol returns, and rolling volatility. |
| [updaters.py](updaters.py) | Four incremental producers with declared dependencies, a simulated returns failure, and two producers run as one invocation. |
| [operations.py](operations.py) | Bound/scoped asset seeding and producer-independent reads. |
| [data/](data/README.md) | Unchanged recorded CSV and provenance. |

Start without a server:

```bash
python -m metatables.examples.tutorial preview
```

Expect **69 price rows**, **66 return rows**, **54 volatility rows**, and **57 moving-average rows**. Continue with the walkthrough
before running the API-dependent commands. The folder is a repository example;
its provider, revisions, scripts and fixture are included in the MetaTables wheel
so the API can execute the reviewed tutorial on a hosted deployment too.

## Debug in VS Code

Open the MetaTables Python project and start **MetaTables: API (18473) + Admin
(19473)**. This launcher reads `configuration.yaml`, where
`local_mode_available: true` enables the Local runtime.

Select an example launch:

- **MetaTables Examples: Local API - DailyReturns root**
- **MetaTables Examples: Local API - RollingVolatility root**
- **MetaTables Examples: Hosted deployment - DailyReturns root**
- **MetaTables Examples: Hosted deployment - RollingVolatility root**

The Local API launches read the running launcher's private connection. The Hosted
deployment launches read the API workflow's deployment name, resolve it through
the SDK, and cache the endpoint. They clear inherited local URL/token settings
and need the matching deployment to exist.

All four open the Debug Console immediately, migrate the tutorial, seed instruments,
invoke the selected root once, and read its output for `SPY` on success. The launch
argument `--prepare-data` enables seeding and producer execution; the migration
script itself only creates/migrates tables. To run
`preview`, `connect`, `seed`, or `update`, change the first value in the launch's
`args`; change `SPY` to `QQQ` or `IWM` to read another instrument. `connect` resolves
and prints the API target without reading tables. There are no input prompts.

The API/Admin launcher writes its current endpoint and private process token to
`~/.local/share/metatables/server.json` with permissions `0600`, and removes
it on shutdown. The local example reads it before importing the SDK. The connection
works with custom API ports. Restart an older API/Admin launch once to create this connection file.

The configuration runs `python -m metatables.examples.tutorial` using the project's `.venv`,
and prints its selected step and API endpoint in the Debug Console.

## Root selection and simulated failures

```bash
python -m metatables.examples.tutorial update --prepare-data --root returns
python -m metatables.examples.tutorial update --prepare-data --root volatility
```

Add `--development-client ~/.local/share/metatables/server.json` to use the running local
launcher, or omit it for hosted discovery.

`DailyReturns` declares `RecordedPrices` as a dependency. `RollingVolatility`
declares that same configured `DailyReturns` producer as its dependency. The
example invokes only the chosen root's `.run()`. The library executes dependencies
and records historical graphs, outcomes, and logs for each invocation.

Each `DailyReturns.update()` attempt raises a simulated error with **50% probability**,
before reading prices or writing returns. This happens even when the finite sample
is already fully ingested. On success, completed samples produce empty incremental
updates. Repeated runs produce new history without changing producer identity.
Random outcomes do not guarantee exactly half of a small batch will fail.

When returns is the root, its failure makes the invocation fail. When volatility is
the root, a failed returns dependency prevents volatility calculation and the
library records volatility as blocked. Inspect both cases in **Runs**. A failed
debug launch stops before reading the output; existing published rows remain.

## Several producers as one invocation

```bash
python -m metatables.examples.tutorial update --prepare-data --root together
```

`MovingAverage` writes its own table and reads the prices directly. `--root average`
runs it alone. `--root together` runs it with `RollingVolatility` through one
`run_updaters` call in `run_together()` ([updaters.py](updaters.py)):

```python
outcomes = run_updaters([build_pipeline("volatility"), build_pipeline("average")])
```

The two dependency graphs, Prices → Returns → Volatility and Prices → Average, become
one graph of four updaters recorded as one invocation with two heads. The prices
update once. Calling `run()` on each producer would update them twice, in two
invocations.

A `DailyReturns` failure blocks the volatility only. The moving average does not
need the returns and still succeeds; `run_updaters` then raises `UpdatersFailedError`
with both outcomes, and the command prints them.

### The same graph in parallel Job runs

On a hosted runtime the four updaters can each run in their own run of one Main
Sequence Job, the repository's **node Job**. The returns and the moving average only
need the prices, so they run at the same time:

```text
Prices ──┬──> Returns ──> Volatility
         └──> Average
```

The call is the one above with the node Job's name
([updaters.py](updaters.py), `run_together`):

```python
outcomes = run_updaters(
    [build_pipeline("volatility"), build_pipeline("average")],
    node_job="Updater node",
)
```

A repository declares two Jobs in its workflow file, the node Job and the Job that
makes the call, which is the orchestrator:

```yaml
resources:
  - key: updater-node              # the node Job: one run executes one updater
    kind: job
    spec:
      name: Updater node
      execution_path: jobs/run_updater_node.py
      cpu_request: "1"             # the size of every updater that declares none
      memory_request: "2"
      max_runtime_seconds: 3600
      automatic_redeployment:
        enabled: true
        tag_regex: null

  - key: update-market             # the orchestrator: builds the plan and waits
    kind: job
    spec:
      name: Market update
      execution_path: jobs/update_together.py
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

Both scripts are in [jobs/](jobs/run_updater_node.py). The node Job's script,
[run_updater_node.py](jobs/run_updater_node.py), is the same in every repository and
only calls `run_updater_node()`. The orchestrator's script,
[update_together.py](jobs/update_together.py), calls `run_together(node_job="Updater
node")`.

From a session against a hosted API, the tutorial command does the same once the node
Job is deployed:

```bash
python -m metatables.examples.tutorial update --root together --node-job "Updater node"
```

The run is still one invocation with two heads, and its graph is the one the in-process
run saves. What changes is where each updater runs: every node's execution carries the
uid of its own Job run, and no frame comes back to the caller. A `DailyReturns` failure
still blocks the volatility only.

An updater that needs more than the node Job declares says so in code, and gets a
larger run of the same Job:

```python
class RollingVolatility(TimeIndexTableUpdater):
    def node_resources(self) -> NodeResources:
        return NodeResources(cpu_request="4", memory_request="16")
```

`--node-job` is refused on a local runtime: a Job run cannot reach an API on this
machine. Without it, every command on this page runs in one process, as before. See
[Run a graph in parallel](../../../../docs/client/run-updaters-in-parallel.md).

Read any output independently after a successful run:

```bash
python -m metatables.examples.tutorial read --root returns --symbol SPY
python -m metatables.examples.tutorial read --root volatility --symbol SPY
python -m metatables.examples.tutorial read --root average --symbol SPY
```

Rolling volatility is the per-symbol sample standard deviation of the last five
trading-session returns, multiplied by `sqrt(252)`. The window is in its hashed
configuration; the default fixture yields 18 volatility observations per symbol.

In Local mode, first initialize the runtime DataSource in **Settings** using **Run
MetaTables migrations**, or select an initialized database. A hosted API's deployment
initializes its runtime database before it rolls out. Startup never runs these
migrations.

Every `seed`, `update`, and `read` invocation first calls the setup script against
its selected API. It reserves the registry and five tutorial tables, upgrades the
reviewed provider to its Alembic head when needed, and finalizes the catalog.
Repeated setup preserves table UIDs and data. Existing tables require `editor`.
`preview` and `connect` skip migration/data setup.

Revision `0002` adds the volatility table after `0001`, and `0003` the moving-average
table; each preserves existing prices, returns, catalog bindings, and run history. Install the updated tutorial package in the application process before applying
the new revision. The API does not load tutorial code.

To run migration setup alone from the repository root:

```bash
python -m metatables.examples.scripts.setup_metatables --development-client ~/.local/share/metatables/server.json
```

For a hosted deployment, omit `--development-client`; normal endpoint discovery
selects the deployment. The application process loads its provider and runs Alembic
using the selected environment connection. No API provider configuration or tutorial
installation is required. The setup script does not accept a
DB URL, seed rows, or run producers. `preview` needs no API or migrated tables. Keep
credentials in the ignored `.env`; the configuration stores no token values
in `launch.json`. Process tokens are never printed; `preview` needs no connection file.
