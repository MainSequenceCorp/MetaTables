---
name: metatables-meta-tables
description: Define, query, or review MetaTables SQLAlchemy contracts, external registrations, names, indexes, foreign keys, cadence, and governed SQL. Use metatables-migrations for the Alembic lifecycle and metatables-time-index-table-updates for producer execution.
---

# MetaTables contracts and queries

Use the installed `metatables` client. The API catalog resource, the client
resource model, and a SQLAlchemy authoring class have different responsibilities.
Read `docs/concepts/architecture.md` and
`docs/concepts/table-contracts-and-lifecycle.md` before choosing a workflow.

For actual endpoint support, consult `docs/reference/capabilities.md`. Do not
infer API support from the presence of an inherited client method. Platform
identity and Git source facts use SDK imports. Table operations and effective
DataSource discovery use `METATABLES_API_URL`. Local development runs the same API
with SQLite behind it; ordinary clients never open local table files. Local
workspaces use separate SQLite catalog and table files for each checkout/branch.

## Authoring decisions

Establish row meaning, ownership, DataSource, physical schema/name, namespace,
logical identifier, time grain if any, and foreign-key targets from the task and
existing models. Clarify only unresolved choices that materially change the
contract. Preserve the user's existing authorization and scope.

- Managed application tables use `PlatformManagedMetaTable` or
  `PlatformTimeIndexMetaTable` and the migration-provider workflow. Use
  [the migrations skill](../meta_table_migrations/SKILL.md) for creation/evolution.
- Existing externally owned tables use `register_external_sqlalchemy_model` with
  their actual physical binding. Registration does not create the physical table;
  see `docs/client/register-existing-tables.md` and `examples/external_table.py`.
- `backend_managed` is a separate low-level API provisioning intent. Do not use it
  as a substitute for ordinary managed application-table migrations.

A UID is catalog identity. An optional identifier is unique in the connected catalog.
A physical binding is DataSource + schema + table name. A catalog
namespace groups resources and grants; it is not a SQL schema. Contract hashes
are fingerprints, not table identity. See `docs/concepts/identity-and-scope.md`.

## SQLAlchemy contract rules

Use `examples/tables.py` as the tested pattern. Declare an explicit
application-prefixed physical name with `schema_table_name(app, concept)`, a
stable logical identifier, and an intention-rich `__metatable_description__`.
Give columns useful `info={"label": ..., "description": ...}` metadata. Explain
row grain and downstream meaning rather than repeating types.

Keep foreign keys and indexes in SQLAlchemy metadata. Reference explicit physical
names using `ForeignKey`/`ForeignKeyConstraint`; do not ask users to hand-author
catalog target UIDs. Alembic renders physical DDL; catalog finalization introspects
it. The client column contract does not itself serialize all FK/index metadata.

For a `PlatformTimeIndexMetaTable`, declare time first in `__index_names__`, the
full observation grain, and a timezone-aware time column. Prefer `time_index` as
the time name for updater compatibility. The mixin automatically creates the
unique index for the full grain; add only additional lookup indexes. Declare
`__cadence__` when the stable observation interval is known.

Physical names remain stable across schema changes. Evolve through new Alembic
revisions; do not recompute identity from columns or rewrite applied history.

## Queries and mutations

Read `docs/client/query-and-mutate.md` and `examples/query.py`. Use
`compile_sqlalchemy_statement` with bound parameters and explicit catalog table
scope/access. Resolve registered physical names instead of guessing them from
identifiers. Declared SQL scope supports authorization; it is not a full SQL
sandbox and does not parse every possible database side effect.

Column search is supported. Description search, search-index refresh, and
inherited convenience sharing/label actions are not supported API workflows.
Labels can be changed through the documented table PATCH path. Authorization is
owned by the API catalog; see `docs/concepts/permissions-namespaces-labels.md`.

Updater output rollback uses `TimeIndexMetaTable.delete_after_date` with an
inclusive time cutoff and explicit dimension/coordinate scope when appropriate.
A null cutoff requires a scope. Do not replace that workflow with ad hoc SQL.
Deletion/cascade requires edit access, relevant protection checks, and explicit
cascade intent; it is not an administrator-role bypass or migration repair.

## Validation

Check authored models, normalization, physical naming, FK targets, and time grain
against the actual workflow. Run relevant behavior tests and the example tests.
State whether validation used local contracts, a disposable database, or a
configured service. Never claim an end-to-end deployment result from an import
check. Preserve published contracts unless the task authorizes their evolution.
