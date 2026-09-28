# ADR 0001: One API execution path with SQLite for local development

Date: 2026-09-28

Status: Accepted.

Updated 2026-09-28: application Environment policy and relationships are removed.

Companion decision: [Main Sequence SDK ADR 0035: Independent Git source and platform execution context](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/metatables_removal/docs/adr/0035-independent-git-source-and-platform-context.md).
The SDK prerequisite is implemented on `metatables_removal`; the current local
checkout includes the authorization-boundary correction and remains the development
dependency until these interfaces are published.

## Context

MetaTables has an installed Python client and an API. The client authors table
contracts, runs producers, and consumes published tables. The API owns catalog
state, permissions, lifecycle admission, and physical data access.

Before this decision, local API mode changed authentication and DataSource lookup but still
required a PostgreSQL catalog. Its physical-source fixture provider accepted only
explicit loopback PostgreSQL or Timescale sources. Separately, client-side SQLite
and DuckDB adapters bypassed the API for some reads, writes, and deletes. Other
operations continued through HTTP, and local storage also changed validation and
incremental filtering. These were different execution paths with inconsistent
semantics.

The desired development workflow is to use the same library and API on a branch
such as `test`, without connecting to platform databases. The branch need not be
registered in Main Sequence. Both the local API catalog and application tables
must default to SQLite. DuckDB support will be removed until its intended use is
defined separately.

This decision replaces client-side local storage and the PostgreSQL-only local
API requirement. The guides and examples describe the implemented shared path.

## Decision

### Application-owned DataSources (amended 2026-09-28)

The owner approved a breaking extraction of DataSource registration and connection
configuration into MetaTables. This supersedes every earlier requirement for SDK
DataSource lookup or a platform runtime-connection endpoint in this decision.

The catalog stores source identity, engine, public connection configuration,
credential Secret references, creator User UID, storage access mode and default
selection. Source management belongs to its creator; table access continues to use
existing table/namespace grants. No Organization or Environment column, constraint,
selector or policy is introduced. Sources referenced by tables or migration state
cannot be deleted. Deleting a source never deletes a platform Secret or physical database.

Passwords and private TLS material use ordinary platform Secrets through the SDK.
The API resolves values in its own SDK context when opening a connection. Secret
operations retain their existing Environment requirement. Local SQLite uses no
platform Secret and works on an unregistered branch. Credentials are neither
returned in source responses nor persisted as plaintext in the catalog.

Local startup registers its SQLite source in the same catalog registry used for
remote sources. Both use the same source resolver and table operations. SQLite, PostgreSQL and TimescaleDB support table workflows. Amended 2026-09-28:
MySQL and MSSQL additionally support source registration, configuration and bounded
connection validation through the same management endpoints. Typed engine
configurations and the database constraint admit both. Optional API-server drivers
are PyMySQL and pyodbc with Microsoft ODBC Driver 18. Credentials remain ordinary
platform Secret references; SDK behavior does not change.

MySQL and MSSQL table adapters are not implemented. Their table capability sets
are empty, default selection is rejected, and both documentation and the Admin
site state this limit. Connection validation does not grant table capabilities.
DuckDB remains unsupported. An additive catalog migration preserves existing
registrations and expands only the engine constraint.

Hosted database provisioning is discontinued. No allocation, billing, provider
lifecycle or special DataSource credential service is ported into MetaTables.
Legacy platform table APIs impose no backwards-compatibility requirement on this
extraction. Platform Secrets and their generic infrastructure remain supported.


### One execution path

Local and hosted use the same client resources, HTTP endpoints, application
services, contracts, authorization rules, producer orchestration, readers, and
migration lifecycle. Runtime configuration chooses connection material and a thin
database communication/dialect adapter. It must not choose another implementation
of MetaTables workflows.

```mermaid
flowchart LR
    User[User application] --> Client[MetaTables Python client]
    Client -->|Same HTTP operations| API[MetaTables API]
    API --> Services[Shared contracts, permissions and workflows]
    Services --> Catalog[Shared catalog persistence]
    Services --> Storage[Shared physical operations]
    Catalog --> CatalogAdapter[Configured catalog engine]
    Storage --> Adapter[Database communication and dialect adapter]
    CatalogAdapter -->|local| LocalCatalog[SQLite catalog]
    CatalogAdapter -->|hosted| HostedCatalog[PostgreSQL catalog]
    Adapter -->|local default| LocalTables[SQLite application tables]
    Adapter -->|hosted| HostedTables[Configured PostgreSQL or Timescale source]
```

All ordinary application-data reads, writes, introspection, statistics, and
deletes go through the API. Client code must not open a database because a
DataSource reports `sqlite`, and updaters must not acquire a second persistence
implementation for local mode. The shared schema-migration connection workflow
is defined below; it applies to both databases.

### SDK and MetaTables responsibilities

| Owner | Responsibility |
| --- | --- |
| Main Sequence SDK | Authentication, authenticated identity, generic Git source context, optional platform branch resolution, and platform Secrets. |
| MetaTables API | Effective DataSource selection, local storage binding, catalog, grants, contracts, lifecycle, physical execution, and database adapters. |
| MetaTables client | Authoring, common HTTP resources, producer logic, readers, and the common Alembic command workflow. |

SDK ADR 0035 is an implementation prerequisite. MetaTables consumes those public
SDK interfaces instead of implementing another Git/platform resolver. No
database engine, local DataSource policy, or MetaTables runtime mode is added to
the SDK.

### Authorization boundary

Platform ownership and membership policy belongs exclusively to the platform
backend. Neither MetaTables nor the SDK implements Organization authorization.
MetaTables has no Organization model, ownership column, membership gate, index,
constraint, request context, or runtime requirement. SDK backend resource fields
remain response data; MetaTables does not copy them into its own models.

MetaTables authorizes its own table and namespace operations using authenticated
User/Team identities, explicit resource grants in the connected catalog.
Local workspaces use separate SQLite files. Per-table deletion protection remains. Missing membership rows are not an application admission gate.

Catalog uniqueness uses DataSource/schema/table physical identity, catalog-wide
idempotency key, and catalog-wide label names/slugs. An additive catalog migration
checks collisions before dropping retired ownership columns and membership state.
Applied historical revisions remain immutable migration inputs, not current models.
Local storage adoption copies an explicitly selected old workspace, upgrades its
catalog, and rebinds source IDs and markers without deleting original files.
This corrects the earlier Organization requirements in this ADR in place, while
preserving independent SDK Git discovery and unregistered-branch development.

### Catalog identity without platform Environment policy

MetaTables has no Environment model, relationship, selection, authorization
predicate, deletion policy, or public scope field. This supersedes the earlier
Environment requirements in this decision. No replacement tenant/scope model is
introduced. SDK identity and Secrets remain opaque integration
boundaries; MetaTables does not inspect their platform policy metadata. This
change requires no SDK implementation changes.

Namespace names, nonempty table identifiers, and operation idempotency keys are
unique in the connected catalog. Physical identity remains DataSource/schema/table.
Catalog transactions serialize mutations using a catalog lock. Authenticated
user/team grants authorize resources directly. Local Git discovery and support
for unregistered branches are preserved, with branch isolation provided by files.

A forward migration checks the stronger keys before any changes, preserves
existing Environment protection as table protection, then removes the policy and
all Environment columns, constraints and indexes. It preserves UIDs, grants,
relationships and operation history; collisions require explicit operator
resolution. Historical migrations remain immutable inputs.

### Local defaults and storage

`METATABLES_LOCAL_RUNTIME` is the sole environment switch. Exact `true` selects
local execution; `false` or an unset variable selects hosted execution. The
runtime profile is derived internally, with no independently configured profile.
The CLI and Vite development launchers set this switch and provide the local
listener and private token. SDK identity, loopback admission, and object grants
remain required.

The existing local launcher selects two separate persistent files,
`catalog.sqlite` and `tables.sqlite`, in an application-owned directory scoped to
the checkout/workspace, canonical repository, and Git branch. Commit SHA
is provenance, not part of the persistent directory identity. Restarting the same
workspace and branch reuses its data; another branch gets a separate catalog and
table store even when its logical identifiers and physical table names match.

Local runtime configuration can override the storage directory and SQLite table
target. These settings are selected by the API at startup, not by an individual
client request. The initial local implementation supports SQLite file overrides;
it does not silently fall back to a platform source when a file or capability is
unavailable. Incompatible inherited database URLs cause an explicit startup
configuration error rather than selecting a remote database.

The API owns a stable local workspace UID for file binding and a local DataSource
UID for storage identity. Neither is registered through platform APIs. SDK login
and authenticated User identity remain required. MetaTables operations do not
select or require a platform Environment.

A local API process is bound to its selected workspace and source snapshot.
Clients must match that context. Branch/source changes require the documented
restart/reselection workflow; they must not silently retarget an existing
producer or connection pool. Existing loopback admission, private-token checks,
and catalog authorization remain in force.

### Effective runtime context

Provide one authenticated API runtime-context descriptor for both modes. It
contains Git provenance when applicable, effective
DataSource metadata, dialect, and supported capabilities. It excludes database
secrets. Hosted configuration obtains platform-owned values through the SDK;
local configuration supplies its own storage binding using SDK identity/source
facts.

Authoring defaults, registration, migration target resolution, updater binding,
and readers use this same effective context. A local-only source UID must never
trigger an SDK directory lookup. A missing platform branch or its missing
`metatables_data_source_uid` must not block the local workflow. Explicit source
selection is validated against the active API context. Cache keys include API
and storage identity, not only the process ID.

### Thin database adapters

Share operation preparation, contract validation, permission checks, lifecycle,
query construction where portable, result envelopes, and recovery logic. Limit
adapter differences to connection lifetime, SQL compilation and parameter
binding, database introspection, transaction/locking primitives, and unsupported
database capabilities. Do not copy the PostgreSQL application services into a
parallel SQLite service tree.

The SQLite adapter must operate on migrated contracts. It must not infer, create,
or alter a managed table during ingestion. Its existing client-side adapter is
not suitable unchanged because its `_ensure_table` performed those actions.

SQLite connections must enforce foreign keys and have explicit transaction,
busy-timeout, connection-lifetime, and write-serialization behavior. The shared
catalog mutation lock contract needs a SQLite implementation; a test-only no-op is insufficient. Catalog and table files remain distinct, so
physical-operation journaling and recovery cannot assume cross-file atomicity.

The supported type/schema contract must cover UUIDs, booleans, nulls, numeric
precision, UTC timestamps and time-index precision, unique grain indexes,
foreign keys, pagination, and default-schema normalization. Unsupported named
schemas, data types, SQL constructs, or migration operations fail explicitly
before effects occur. SQLite does not advertise PostgreSQL roles, Timescale
extensions, hypertables, compression, or retention policies.

### SQL and migrations use the same workflow

Extend the compiled-operation contract with SQLite dialect and parameter binding.
The client compiles against the effective DataSource's advertised dialect using
the common helper and request envelope. The API validates that dialect against
the selected source. Arbitrary PostgreSQL SQL is not translated into SQLite SQL.
Examples that use dialect-specific inserts must use the common dialect-aware
helper rather than a second local tutorial implementation.

Keep one application migration workflow for both databases:

1. The client resolves the effective API context and migration provider.
2. The API authorizes and reserves the registry and managed table resources.
3. The API supplies a scoped migration target for its effective DataSource.
4. The same client-side Alembic runner executes the provider revision against
   that target through the appropriate connection/dialect adapter.
5. The API introspects, validates, and finalizes the reserved resources.

This retains the existing shared Alembic execution location. PostgreSQL may
require scoped credentials and owner-role handling; SQLite uses the API-selected
local file on the same host and has no database roles. These differences belong
in the migration connection adapter. Connection details are returned only by
the authorized migration-target operation, not the general context descriptor.
The local launcher and migration client therefore require the same filesystem
view of the selected file.

There is no local-only API Alembic runner, separate schema-creation shortcut, or
`create_all` alternative. If migration execution location changes later, that
requires a decision applying consistently to both adapters. Catalog migrations
remain a separate history, executed through one common startup/upgrade workflow
against the selected catalog engine.

### Remove DuckDB and the client storage bypass

Delete the DuckDB adapter and its Parquet/object-store/UI paths, loaders, source
constructors, aliases, exports, dtype mappings, dispatch branches, and associated
support tests. Remove the DuckDB/PyArrow optional extra where those dependencies
exist solely for this adapter. Remove its supported-capability entries, guide
instructions, example variants, generated copies, and skill guidance. Historical
decision records may explain the removal without advertising support.

Once API-owned SQLite replaces the remaining client path, remove client storage
factories and `SessionDataSource.set_local_db` behavior. Eliminate source-type
exceptions in validation, serialization, incremental filtering, persistence,
reads, statistics, and deletion. Do not retain aliases that silently select
SQLite when DuckDB is requested, or delete users' existing database/Parquet files
as a side effect of removing code. “Branches” here means conditional code paths,
not deletion of Git branches or repository history.

## Alternatives considered

- Removing DuckDB while leaving client-side SQLite would preserve two execution
  paths and is insufficient.
- Changing only the local DataSource default would leave PostgreSQL-only
  connections, SQL, migration responses, and client source resolution broken.
- Copying API workflows for SQLite would duplicate lifecycle and permission
  logic and allow their behavior to drift.
- Registering fake platform branch/source records or adding a MetaTables-only
  SDK bypass would put context policy in the wrong project.
- A local-only migration runner would split schema behavior; this decision
  retains one runner with database-specific connection adapters.

## Consequences and compatibility

Removing the client adapter helpers and the optional extra is a breaking public
change. Release notes must identify removed interfaces and point users to the
local API workflow. No automatic migration of existing file-adapter data is
promised. Preserve the current SDK prerequisite until the companion interfaces
are available in a published dependency.

The common path reduces semantic divergence, but SQLite is not a PostgreSQL
emulator. Backend-specific features require explicit capabilities. Authenticated
local development does not imply fully offline authentication or access to
platform resources without their required context.

## Implementation order

1. Implement SDK ADR 0035 on `metatables_removal` and its context tests.
2. Remove DuckDB's complete supported surface and verify distribution contents.
3. Add API-owned local context, branch-scoped SQLite defaults, and effective
   source discovery; update the common client context consumers.
4. Implement SQLite communication/dialect adapters for shared catalog and
   physical operations, compiled SQL, locking, and migration targets.
5. Remove the client storage bypass and local-only validation exceptions.
6. Update architecture, runtime guides, examples, skills, capability inventories,
   and generated references after the behavior is implemented.

## Acceptance criteria

- SDK access decisions come only from backend responses; no ownership preflight
  or expected-Organization argument is required by MetaTables.
- Current catalog models, constraints, API responses, client models, workspace
  identity and migration roles have no platform ownership or Environment dimension.
- Fresh and upgraded catalogs have the same schema. Conflicting physical keys,
  label keys, namespace names, table identifiers or idempotency keys fail preflight without partially migrating.
- Existing local stores can be explicitly adopted with rows, grants and migration
  history preserved; different branches remain isolated.

- A fresh unregistered `test` branch starts the local API with no PostgreSQL
  service, physical-source fixture file, or platform branch/DataSource creation.
- The real client/API tutorial performs reserve, Alembic migration, finalize,
  seed, producer execution, and independent reads: three assets, 69 prices, and
  66 returns. Repeating the run and restarting preserve the expected rows.
- Different branches remain isolated; switching back restores earlier state.
  Explicit local overrides route every operation and migration consistently.
- One parameterized behavioral suite exercises both database adapters through
  the same services and client operations. Only database provisioning and the
  adapter configuration differ.
- Local integration tests reject platform physical-credential retrieval and
  PostgreSQL connections. SDK authentication/context can be stubbed at their
  boundary; catalog and physical execution must be real SQLite operations.
- Tests cover permissions, uniqueness, foreign keys, precision, incremental
  boundaries, concurrency, capability failures, and operation recovery.
- Ordinary client operations cannot open local database files. The common
  authorized Alembic migration connection is tested separately for both engines.
- Hosted PostgreSQL/Timescale behavior continues to pass its relevant checks;
  removed DuckDB modules and extras are absent from clean distributions.
- Documentation builds and boundary checks pass, with no second local workflow
  presented as a supported alternative.

## Implementation and verification

The authenticated `/runtime-context/` endpoint supplies both clients with their
effective DataSource. Local mode uses SDK Git source facts and does not
resolve or register a platform branch. The client does not cache effective
context globally, so changing API or storage cannot reuse an old source binding.

`METATABLES_LOCAL_STORAGE_DIR` selects the parent directory;
`METATABLES_LOCAL_TABLES_FILE` overrides the table file; an absolute SQLite
`METATABLES_CATALOG_DATABASE_URL` can override the catalog file. Atomic scope
markers prevent a file override from joining another workspace or serving both
purposes. Existing file-adapter data is left in place.

Both SQLite catalog mutations and table writes use explicit `BEGIN IMMEDIATE`
transactions with foreign-key enforcement and a 30-second connection busy timeout.
Bounded physical operations select a 5-second lock timeout. The
catalog uses WAL. Application DDL uses the same Alembic reservation/finalization
workflow as PostgreSQL. SQLite rejects named schemas, exact decimal, unsigned
64-bit integer, array, PostgreSQL JSONB, and specialized index contracts.
Timestamps require UTC offsets and preserve microseconds; finer precision is
rejected rather than truncated. UUID coordinate filters use the same contract
conversion for reads and deletes.

The breaking removals include `metatables.local_data`,
`metatables.code_repository_data_source`, the `local-data` extra,
`DataSource.create_duckdb`, `DataSource.get_or_create_duck_db`,
`DataSource.insert_data_into_local_table`, `DataSource.get_earliest_value`,
`SessionDataSource.set_local_db`, and the old storage-type constants. Use the
local API and its effective DataSource instead.

The authorization correction removes Organization fields and membership admission
from current catalog models, request context, providers, and client responses.
`DataSource` is a MetaTables API projection, without inherited SDK directory or
runtime-connection methods. DataSource registration and connection resolution belong exclusively to this API.
Environment fields and `scope_kind`/`scope_uid` are removed from API and client
models. Git provenance is present only for local workspace validation.

Catalog revisions `0010_remove_organization` and `0011_remove_environment` upgrade existing installations with
collision preflight. SQLite migrations suspend foreign-key enforcement outside
the transaction while rebuilding tables, validate references before commit, and
restore enforcement afterward. This avoids cascading data loss during a table
rebuild. Both SQLite and PostgreSQL tests seed catalog relationships and verify
preservation and collision rollback. `metatables local-storage adopt` copies and
rebinds an earlier store; its tests also verify original files remain unchanged.

Verification uses real HTTP, migrated catalog databases, and physical tables:

- The same tutorial suite runs against SQLite, an explicit SQLite file override,
  and PostgreSQL, including restarts, migration reservation/finalization,
  producers, independent readers, uniqueness, foreign keys, and tail deletion.
- Branch switching isolates stores and switching back restores them. Local tests
  fail if platform physical credentials, DataSource lookup, or PostgreSQL
  connections are attempted.
- SQLite tests exercise overlapping concurrent writers, rollback after failed
  replacement, UUID selections, timestamp precision, and absent-table failure
  without schema creation.
- Dependency-boundary, documentation, generated-reference, and clean package
  checks guard the retired surface and the shared client/API path.

SDK identity and hosted ingress verification are stubbed in the behavioral
suite; the tests do not claim a live platform login or Timescale extension run.
The existing PostgreSQL service and authorization suites remain part of the
required test run.

## Related material

- [Current architecture](../concepts/architecture.md)
- [Current local runtime](../operations/local-runtime.md)
- [Migration workflow](../client/define-and-migrate-tables.md)
- [Executable tutorial](../client/tutorial.md)
- [SDK ADR 0034: SDK ownership boundary](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/metatables_removal/docs/adr/0034-remove-metatables-from-sdk.md)

The source registry advertises only the implemented SQLite, PostgreSQL and
TimescaleDB adapters. Unsupported historical engine types are rejected at registration.
