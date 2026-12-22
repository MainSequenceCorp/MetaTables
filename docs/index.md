# MetaTables documentation

When teams build apps independently, a field called `price` might mean the
last trade in one app and the daily closing price in another. Connecting the
databases still leaves every team guessing which price to use.

**MetaTables is a shared, storage-agnostic data layer for applications.**
A team can publish a table of closing prices with its definition, units and
source. Other apps can find and reuse that table with the right permissions.
Teams can trace where the data came from and see which apps depend on it.

MetaTables integrates with [Main Sequence Software Factory](https://www.main-sequence.io/).
When you build an app with a coding agent, it can look up existing tables
and their definitions before creating new ones.

<video controls playsinline preload="none" width="1280" height="720"
       style="width: 100%; height: auto; aspect-ratio: 16 / 9;"
       aria-label="MetaTables — One shared language (3 minutes, 59 seconds)"
       poster="assets/video/metatables.jpg">
  <source src="https://github.com/user-attachments/assets/0433a17b-0053-40bb-9f82-9303ba496831" type="video/mp4">
  <track kind="captions" src="assets/video/metatables.en.vtt" srclang="en" label="English">
</video>

[Watch MetaTables in action (3:59)](https://github.com/user-attachments/assets/0433a17b-0053-40bb-9f82-9303ba496831) · [English captions](assets/video/metatables.en.vtt)

## How it works

Use the [Python client](client/installation-and-connection.md) to
[register an existing table](client/register-existing-tables.md) or
[define a new one](client/define-and-migrate-tables.md). The catalog describes
each table. The [API](api/overview.md) checks permissions and runs queries
against the database that holds the rows.

The client interface stays the same across supported databases. Each deployment
uses one [DataSource](concepts/data-sources.md) for the catalog and table data.
For local development, initialize SQLite in Settings. Hosted deployments
initialize their database before rollout. The [architecture diagram](concepts/architecture.md)
shows both configurations.

## Concepts

- [Architecture and glossary](concepts/architecture.md): the client, API, catalog, and physical storage.
- [Identity and scope](concepts/identity-and-scope.md): UIDs, identifiers, physical names, and namespaces.
- [Contracts and lifecycle](concepts/table-contracts-and-lifecycle.md): table representations, ownership, and provisioning.
- [Time-index tables and updates](concepts/time-index-tables-and-updates.md): observation coordinates, producers, dependencies, and statistics.
- [Runs and execution graphs](concepts/runs-and-execution-graphs.md): invocations, root and dependency attempts, historical graphs, outcomes, and logs.

## Security model

Application administration and table ownership are separate. Organization admins
manage global Settings and Security; anyone can create namespaces and tables and owns what they create.
ADR 0002 records the permission model; ADR 0013 establishes application-owned
migrations using the environment connection.

- [Overview and implementation status](security/index.md): platform facts and application-owned permissions.
- [Administration, actions and roles](security/permissions.md): global operations and the roles on namespaces and tables.
- [Ownership, sharing, and inheritance](security/ownership-and-sharing.md): the central grant model, Teams for people and branches for workloads, revocation, and examples.
- [Current API behavior](concepts/permissions-namespaces-labels.md): implemented roles and present limitations.

## Python client

- [Installation and connection](client/installation-and-connection.md)
- [Upgrade a legacy application](client/upgrade-legacy-app.md)
- [First API request](client/quickstart.md)
- [Tutorial: recorded prices to a readable table](client/tutorial.md)
- [Define and migrate managed tables](client/define-and-migrate-tables.md)
- [Register existing tables](client/register-existing-tables.md)
- [Query and mutate](client/query-and-mutate.md)
- [Build an updater](client/build-an-updater.md)
- [Read existing time-index tables](client/read-existing-time-index-tables.md)
- [Local storage](client/local-storage.md)

## API and operations

- [API overview](api/overview.md) and [authentication and errors](api/authentication-and-errors.md)
- [Tables, queries, and migrations](api/tables-and-migrations.md)
- [Time-index data and updates](api/time-index-and-updates.md)
- [Generated HTTP reference](api/reference.md)
- [Configuration](operations/configuration.md), [local runtime](operations/local-runtime.md), and [hosted runtime](operations/hosted-runtime.md)
- [Catalog migrations](operations/catalog-migrations.md)
- [Recovery, deletion, and observability](operations/recovery-and-observability.md)

## Reference and contribution

- [Python exports](reference/python.md), [CLI](reference/cli.md), and [capabilities](reference/capabilities.md)
- [Architecture and dependency boundaries](contributing/architecture-and-boundaries.md)
- [Testing](contributing/testing.md) and [documentation maintenance](contributing/documentation.md)
- [Publishing and releases](contributing/releasing.md)
- [Executable examples](examples/README.md)

Architecture choices and breaking storage changes are recorded in [the ADR index](adr/index.md).
