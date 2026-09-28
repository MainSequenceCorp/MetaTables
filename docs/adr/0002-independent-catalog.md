# ADR 0002: Independent MetaTables catalog foundation

Status: adopted for Stage 1 catalog foundation, 2026-09-26. Permission,
search-vector, and physical-operation details remain open.

Amended 2026-09-27 for backend-managed physical creation: a new catalog row may
remain `reserved` while its physical DDL is outstanding. It becomes `active`
only in the catalog transaction that records the physical operation as
`applied`. A definite failure or uncertain outcome leaves the row reserved.

## Context

The new application must own TS catalog state without joining Django's
database. Its records refer to Main Sequence Organizations, Environments,
DataSources, Users, Teams, and CodeRepositoryBranches by public UID. The
cutover discards old Django TS records while preserving physical database
tables and rows. The catalog therefore starts from a fresh schema.

## Decision

Use a separate PostgreSQL catalog with SQLAlchemy 2 and Alembic migrations.
`METATABLES_CATALOG_DATABASE_URL` is the service's catalog credential; it is
not a physical DataSource credential. Unit tests may use SQLite to exercise
portable relational constraints, but PostgreSQL is the deployment target.
Public resource identities are UUIDs. Foreign keys are confined to this
catalog; Django-owned resources appear only as UIDs with no database FK.

Namespace names are normalized before persistence and unique per Environment.
MetaTable identity separates its public UID from its physical
`(organization_uid, data_source_uid, physical_schema, physical_table_name)`
identity. A nullable physical schema is stored as an empty string so the
database uniqueness constraint still applies when a backend uses its default
schema. Before a production physical registration, the DataSource adapter
must resolve the effective default schema and check that an explicit schema
does not name the same physical table as an unresolved default-schema row.
That adapter is outside the current checkpoint. A nonempty logical identifier
is unique per Environment.

The three MetaTable state axes remain separate: management mode, schema
management mode, and provisioning status. Time-index-specific metadata has a
one-to-one catalog row rather than Django multi-table inheritance. Updates
will use explicit tables and dependency edges instead of polymorphic Django
models. Catalog transactions cannot encompass physical DDL on a DataSource;
an operation record will track the separate effect and recovery outcome.
Cooperating PostgreSQL catalog commands take a transaction-scoped advisory
lock by Environment UID before protection, Namespace, registration, or graph
cycle decisions that must observe a serialized state.

Both backend-managed and Alembic-managed platform tables may be reserved.
External registrations remain active only. A backend-managed registration
must start reserved and must not advertise normal physical usability before
its DDL succeeds. The
physical create use case activates the record and marks its journal applied
in one catalog transaction after the external commit. If the physical effect
or catalog binding is uncertain, reconciliation is required before activation.

## Consequences and limits

Fresh migrations must run against an empty catalog and must not read Django's
TS tables. The application must enforce the same-Environment and ownership
rules for UID references that a cross-database FK cannot express. The
caller authentication and application-owned permission context are outside this foundation;
these internal catalog routines are not exposed through an unauthenticated
FastAPI data route. Search vector dimensions and local permission semantics
need separate review before their tables are finalized.
