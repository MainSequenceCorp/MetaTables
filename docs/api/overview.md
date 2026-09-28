# MetaTables API

The API owns its catalog and executes authorized operations on selected
physical DataSources. Its resources describe tables, time-index profiles, update
nodes, current update details, and run history.

| Resource | Base path | Purpose |
| --- | --- | --- |
| DataSource | `/data-sources/` | Register and manage PostgreSQL, MySQL and MSSQL connections; validate current Secret-backed credentials. |
| MetaTable | `/meta-tables` | Contracts, metadata, registration, physical operations, SQL, and migration connections. |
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
checks grants and lifecycle, resolves the registered connection and its platform Secret references through the SDK, checks
source capabilities/access mode, then invokes the physical adapter. Catalog and
physical effects have separate transactions.

Public table responses contain metadata, physical binding, relationships, and
scope UIDs. DataSource display metadata comes from the MetaTables catalog; listing a catalog table never fetches database credentials just to show
its name. Missing metadata leaves stable UID references visible. Extra connection
arguments and credential material are not projected into table responses.

The API's root route is a process response, not a catalog or physical database
readiness check. Configure and verify both dependencies before serving storage
traffic.

The authenticated `GET /runtime-context/` descriptor identifies the active scope,
effective DataSource, dialect, and capabilities without connection secrets. Local
mode uses API-owned SQLite files; hosted mode uses application-owned registrations. See [DataSource management](data-sources.md) for engine support and installation requirements.
