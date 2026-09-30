# MetaTables market tutorial

Follow the [walkthrough](../../docs/client/tutorial.md) from the repository root.
It illustrates three related table contracts, schema revisions, seeding instruments,
run a price updater and its dependent return updater, then read the published data.
All table, migration, updater, and reader operations import the `metatables` library.

| File | Purpose |
| --- | --- |
| [tables.py](tables.py) | Asset, daily adjusted close, and daily return contracts. |
| [migrations/](migrations/__init__.py) | Provider, selected models, and a complete initial Alembic revision. |
| [frames.py](frames.py) | Pure fixture loading and per-symbol return calculation. |
| [updaters.py](updaters.py) | Incremental producers with an explicit dependency. |
| [operations.py](operations.py) | Bound/scoped asset seeding and producer-independent reads. |
| [data/](data/README.md) | Unchanged recorded CSV and provenance. |

Start without a server:

```bash
python -m examples.tutorial preview
```

Expect **69 price rows** and **66 return rows**. Continue with the walkthrough
before running the API-dependent commands. The folder is a repository example;
its provider, revisions, scripts and fixture are included in the MetaTables wheel
so the API can execute the reviewed tutorial on a hosted deployment too.

## Debug in VS Code

Open the MetaTables Python project and start **MetaTables: API (18473) + Admin
(19473)**. This launcher reads `configuration.yaml`, where
`local_mode_available: true` enables switching storage modes in Admin Settings.

Select one of the two example launches:

- **MetaTables Examples: Local API** reads the running launcher's private connection.
- **MetaTables Examples: Hosted deployment** reads the API workflow's deployment
  name, resolves it through the SDK, and caches the endpoint. It clears inherited
  local URL/token settings and needs the matching deployment to exist.

Both open the Debug Console immediately, migrate the tutorial, seed instruments,
run the price/return pipeline, and then run `read` for `SPY`. The launch argument
`--prepare-data` enables seeding and producers; the migration script itself only
creates/migrates tables. To run
`preview`, `connect`, `seed`, or `update`, change the first value in the launch's
`args`; change `SPY` to `QQQ` or `IWM` to read another instrument. `connect` resolves
and prints the API target without reading tables. There are no input prompts.

The API/Admin launcher writes its current endpoint and private process token to
the ignored `.local/development-client.json` with permissions `0600`, and removes
it on shutdown. The local example reads it before importing the SDK. The connection
works with either Local or Hosted storage selected in Settings, including custom
API ports. Restart an older API/Admin launch once to create this connection file.

The configuration runs `python -m examples.tutorial` using the project's `.venv`,
and prints its selected step and API endpoint in the Debug Console.

First initialize the runtime DataSource in **Settings** using **Run MetaTables
migrations**, or select an initialized database. Neither local nor hosted startup
runs these migrations automatically.

Every `seed`, `update`, and `read` invocation first calls the setup script against
its selected API. It reserves the registry and three tutorial tables, upgrades the
reviewed provider to its Alembic head when needed, and finalizes the catalog.
Repeated setup preserves table UIDs and data. Existing tables require Writer access.
`preview` and `connect` skip migration/data setup.

To run migration setup alone from the repository root:

```bash
python -m examples.scripts.setup_metatables --development-client .local/development-client.json
```

For a hosted deployment, omit `--development-client`; normal endpoint discovery
selects the deployment. The API must enable `market-tutorial` in
`application_migration_providers` and have the provider installed/importable.
This checkout's `configuration.yaml` enables it. The script does not accept a
DB URL, seed rows, or run producers. `preview` needs no API or migrated tables. Keep
credentials in the ignored `.env`; the configuration stores no token values
in `launch.json`. Process tokens are never printed; `preview` needs no connection file.
