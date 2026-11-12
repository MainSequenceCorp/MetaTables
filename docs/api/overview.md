# MetaTables API

The API owns its catalog and executes authorized operations on selected
physical DataSources. Its resources describe tables, time-index profiles, update
nodes, current update details, and run history.

| Resource | Base path | Purpose |
| --- | --- | --- |
| Runtime context | `/runtime-context/` | Initialize the application with runtime mode, API endpoint, verified hosted Environment, and the nullable DataSource setting. |
| DataSource | `/data-sources/` | Register and manage PostgreSQL, MySQL and MSSQL connections; validate current CredentialStore references. |
| MetaTable | `/meta-tables` | Contracts, metadata, registration, physical operations, SQL, and table-owned access grants. |
| Namespace | `/namespaces` | Permission-filtered list, detail, and assigned table reads. |
| TimeIndexMetaTable | `/time-index-meta-tables` | Time-index metadata, scoped reads/deletes, statistics, and inherited table operations. |
| TimeIndexTableUpdate | `/time-index-table-updates` | Configured producers, dependencies, execution state, and chunk ingestion. |
| Update details | `/time-index-table-update-details` | Current update state and batch changes. |
| Table update run | `/table-update-runs` | Recorded executions. |

The [generated reference](reference.md) lists exact mounted methods and paths,
including slash conventions and time-index aliases. The API also exposes
`/openapi.json` and `/docs`. Client method availability is tracked separately in
[capabilities](../reference/capabilities.md): an inherited Python method is not
proof that a corresponding endpoint exists.

A storage operation authenticates the caller, resolves current catalog membership,
checks grants and lifecycle, resolves the registered connection and its credential references through the injected CredentialStore, checks
source storage access mode, then invokes the selected database backend. Catalog and
physical effects use the connection adapter's transaction rules; SQLite shares the request transaction through savepoints.

Public table responses contain metadata, physical binding, relationships, and
scope UIDs. DataSource display metadata comes from the MetaTables catalog; listing a catalog table never fetches database credentials just to show
its name. Missing metadata leaves stable UID references visible. Extra connection
arguments and credential material are not projected into table responses.

The API's root route is a process response, not a catalog or physical database
readiness check. Configure and verify both dependencies before serving storage
traffic.

`GET /runtime-context/` initializes the application before any catalog tables exist.
It reports mode, SDK display context, bootstrap state and the active source. Its
`bootstrap.managed_by` is `deployment` in Hosted, where the deployment's migration Job
initializes the declared runtime database and Settings is read-only
([hosted runtime](../operations/hosted-runtime.md#api-pods-and-settings)). It is
`settings` in Local, where Settings uses `/runtime-bootstrap/configure/`, `/migrate/`
and `/activate/` to inspect, explicitly initialize, or select the SQLite file; Hosted
answers 409 to those three. Startup never runs Alembic. See
[runtime bootstrap](../operations/catalog-migrations.md).
`GET /runtime-context/?transfer_contract=1` is the data path's descriptor, which
clients read before compiling and transferring rows: the runtime DataSource, its SQL
dialect and the [transfer limits](../client/bounded-transfers.md#discover-limits),
answered from memory, without the bootstrap, credential-store or hosted Environment
and Agent details.
Local mode also exposes `POST /runtime-bootstrap/destroy-local/` for an explicit,
confirmed workspace reset. It removes the selected local database and returns to
initialization without running migrations. Hosted runtimes reject this endpoint.

The descriptor also reports `local_mode_available` and `runtime_instance_id`. The
local developer API always runs Local; there is no runtime-mode switch. Runtime
reconfiguration in Settings returns 409 while other work is active, and application
requests receive 503 while it runs. Clients reload `/runtime-context/` and clear
their views after a new instance appears. Admin sends
`X-MetaTables-Runtime-Instance`; a value from a previous runtime is rejected with
409. The identity names the runtime binding (mode, runtime database, DataSource,
activation and catalog revision), so it survives an API restart or deploy and is
the same on every pod.

`GET /runtime-context/` reports `is_admin` and the admitted `user_uid`.
Application migration availability is independent of API provider configuration:
the client loads its provider and requests the selected environment connection.
See [migration connections](tables-and-migrations.md#migration-connection).
Admin system migrations remain separate.

The [Security section](../security/ownership-and-sharing.md#http-interface)
documents roles on tables and namespaces, access explanations, audit history,
and admin resource recovery. Table responses include effective access and action
permissions; UI visibility does not replace API enforcement.
