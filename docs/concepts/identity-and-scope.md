# Identity and scope

A table has several identities. Keep them separate when authoring, resolving,
migrating, or deleting a resource.

| Identity | Scope and purpose |
| --- | --- |
| `MetaTable.uid` | Public catalog UUID, used by HTTP resources and grants. |
| Concept name | Optional name people use for what the table holds. Several tables can share one, so it identifies none. |
| `identifier` | Older second name, unique in the connected catalog. No longer required: a table without one gets its namespace and table name, such as `ledger__account`. |
| Physical binding | DataSource UID + SQL schema + table name identify one physical relation in the catalog. |
| Update identity | Update hash + output table UID identify a configured producer record. |
| Contract fingerprint | Optional deterministic utility output; it is not a table UID or an automatic table name. |

The authenticated `/runtime-context/` descriptor supplies effective DataSource
metadata, dialect, parameter style, and default schema. Local responses also carry Git provenance
so a client cannot accidentally use an API started from another branch. Each
local workspace has one SQLite database for system and user tables, selected by
canonical repository, checkout, and Git branch. Hosted APIs use the PostgreSQL,
TimescaleDB, MySQL or MSSQL runtime DataSource their deployment declares, for both
roles; the deployment's migration Job initializes it. Local Settings initializes or
selects the SQLite file. Both use the same bootstrap operation.

The SDK supplies trusted User identity, membership answers for the Teams MetaTables
grants name, the code repository branch a workload caller is declared on, Organization admin status,
and independent Git source facts. MetaTables owns workspace identity and
role bindings on tables and namespaces. It does not store an independent membership
registry or replicate platform Organization policy. See the implemented
[Security model](../security/index.md) for administration, sharing, and revocation.

## A namespace is a schema

A **namespace** is a schema of the database, and a table is in exactly one
([ADR 0042](../adr/api/0042-a-namespace-is-a-database-schema.md)). It is also what access is
granted on: a role on a namespace applies to every table in it. Its name is unique in its
DataSource.

| Engine | A namespace is | Table `account` of `ledger` |
| --- | --- | --- |
| PostgreSQL, TimescaleDB, SQL Server | a schema | `ledger.account` |
| MySQL | a database | `ledger.account` |
| SQLite | the start of the table's name, in the one file | `ledger__account` |

The API creates the schema together with the namespace, when the first table is registered in
it. An imported table's namespace is the schema it is already in.

Two other names are independent of it. A **migration namespace** identifies a provider's
Alembic stream. An updater **hash namespace** isolates configured producer identities; changing
it does not create a different output table.

## Author physical names explicitly

Write the table's name by hand, without the application: `account` in namespace `ledger`.
Declare descriptions, concept names, the namespace, and column metadata alongside the
SQLAlchemy model. Authored Alembic-managed physical names are stable across contract changes;
schema evolution uses revisions.

The low-level API creation path for `backend_managed` tables chooses its own
physical name. It is distinct from the ordinary provider-based authoring path.

Provider reconciliation resolves by DataSource UID, physical schema, and physical
table name, then validates provider and lifecycle state. The client names a table the same way
on every engine, and the API stores `ledger__account` for it on SQLite. Do not use an optional
identifier as a substitute for this binding. Anyone with `tables.get` can resolve an existing
time-index table by UID, identifier, or explicit physical identity, with the
connected catalog and resource visibility checks still applied.
