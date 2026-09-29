# Local runtime

Local development uses the same API, client resources, contracts, migrations,
producers and readers as hosted execution. Its runtime DataSource is one persistent
SQLite file containing both MetaTables' system tables and application rows. Git
checkout and branch determine the default workspace; unregistered branches work.

## Launch

Set `local_mode_available: true` in `configuration.yaml`. The repository's supervised
VS Code launcher starts the API on `18473` and Admin on `19473`. Settings can switch
between Local and Hosted while retaining these ports. Standalone Python development
can run:

```bash
export METATABLES_API_URL=http://127.0.0.1:18473
export METATABLES_LOCAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
metatables serve --local
```

The launcher validates a private loopback listener and uses the ordinary SDK login
for user identity and independent Git discovery. Browser writes require the configured
exact loopback origin. Native clients use the private token and their Git descriptor.
A client from another branch or checkout is rejected. The SDK retains its Environment
requirement on operations that need platform Secrets; local SQLite needs no Secret.

## Initialize explicitly

Open **Settings**, review the prefilled **SQLite file**, and click **Check DataSource**.
For a new workspace, click **Run MetaTables migrations**. The API creates the system
schema and then records this same file as its runtime DataSource. An existing compatible
file can instead be selected with **Use this DataSource**. Both modes follow
[the same bootstrap lifecycle](catalog-migrations.md).

Local launch does **not** run Alembic. Before initialization, Settings is available
and ordinary catalog routes return 503. Application-table migration execution is
blocked until API-mediated execution is available; this also applies locally.

## Switch modes in one Admin site

Register a hosted connection under **Admin → Data Sources**, then choose Hosted under
**Settings → Runtime mode** and select the registered DataSource. **Switch to Hosted**
stops the old worker before starting the selected mode; it never copies data. A fresh
Hosted runtime can start without a database, so Settings remains available.
Failed worker startup restores the previous worker. Mode selection is recorded in
`.local/runtime-selection.json`; successful DataSource selection is recorded separately
in `.local/runtime-data-sources.json` using public settings and Secret references only.

The API refuses switching or source reconfiguration while other requests, open
migration connections, reserved migrations, unfinished updates or unresolved physical
operations exist. Stale runtime-instance headers are rejected after a transition.
No new direct migration connections are issued.

A standalone `metatables serve --local` process has no mode-switching supervisor.
Shared hosted deployments disable local mode. Switching affects the whole API instance.

## Workspace storage

The default file is:

```text
~/.local/share/metatables/<workspace-uid>/metatables.sqlite
```

`METATABLES_LOCAL_STORAGE_DIR` changes the root before workspace selection. Settings
can configure an absolute SQLite file. An initialized file carries a workspace marker;
another checkout or branch cannot claim it. Commit changes within a branch reuse its
storage; another branch receives another workspace. Selected file pointers are keyed
by workspace identity, so returning to a branch restores its source.

The runtime source remains fixed while active. The Data Sources page displays it but
cannot retarget, disable or delete it. Source selection belongs to Settings, where the
complete runtime binding changes together. `METATABLES_CATALOG_DATABASE_URL`,
`METATABLES_LOCAL_TABLES_FILE` and `METATABLES_DATA_SOURCE_UID` cannot select independent
parts of the runtime. Remove these retired settings from launch environments.

Earlier development stores require [recreation from the current baseline](catalog-migrations.md#development-schema-baseline).
Use [Destroy local database](catalog-migrations.md#destroy-a-local-development-database)
in Settings to delete this workspace's current or older local store, then explicitly
run MetaTables migrations. Nothing is deleted automatically during startup or mode changes.
Back up the single database and its workspace marker
together, after stopping writers or using SQLite's backup API.

## SQLite capabilities

SQLite supports ordinary managed/external table workflows, contracts, incremental
updates and governed SQL within its dialect. PostgreSQL-specific SQL, database roles,
Timescale hypertables and policies are unavailable. Select expressions and writes must
use the API-advertised dialect; SQL is not translated between engines.

The SQLite adapter shares the request's transaction for catalog and physical work.
Physical savepoints preserve rollback semantics and avoid two writers competing for
the same file. Application migration connections are blocked; see the
[security boundary](../security/index.md).
