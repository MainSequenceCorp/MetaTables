# MetaTable catalog concept

A MetaTable is a catalog record connecting a physical table to a public UID,
an owning Organization Environment, a DataSource, an optional logical identifier,
a neutral table contract, and reflected metadata. The current Django source is
[`MetaTable`](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/meta_tables.py)
and the existing behavior is described in the
[Django MetaTable reference](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/docs/tdag/ts_manager/meta_tables.md).
This page distinguishes the implemented catalog foundation from operations still to port.

## Identity and ownership

The public MetaTable UID identifies the *catalog record*. Its physical identity
is the selected DataSource UID, physical schema, and unqualified physical table
name. The logical identifier, when supplied, is unique within the owning
Environment. New application records will refer to Django-owned Environment,
DataSource, and User/Team identities by UID; they will not hold cross-database
foreign keys. The application owns the MetaTable record and all its TS grants.

The agreed cutover discards existing Django TS catalog records and UIDs while
leaving existing physical tables and rows untouched. New registration of one of
those physical tables would be a later explicit operation. Stage 1 must not
operate on production physical tables.

## Separate lifecycle axes

| Axis | Values | Meaning |
| --- | --- | --- |
| Management mode | `platform_managed`, `external_registered` | Who owns the catalog registration boundary. |
| Schema management mode | `backend_managed`, `alembic_managed`, `external_registered` | Who changes physical DDL. |
| Provisioning status | `reserved`, `active` | Whether normal data operations may rely on a physical table. |

An Alembic-managed platform table may be reserved before finalization. A
backend-managed platform table may also be reserved while physical DDL is
pending; new backend-managed registrations must start reserved. Normal table
operations must not treat a reserved row as physically usable. An active
row must not be downgraded to reserved by an introspection or retry error.
External registration is active only after a physical table can be described.

The [relational table contract](table_contract.md) has a pure normalization
function in `api.backend.contracts`. Internal catalog registration calls it when
a contract is supplied and stores column, index, and foreign-key projections.

## Operations still to port

The application has protected routes for selected catalog reads, introspection,
contract edits, ordinary deletion, update chunk writes, and part of managed
finalization. Public registration, search refresh, arbitrary SQL, cascade
deletion, and the remaining [client operations](../python_package/http_operation_map.md)
still need complete application-owned behavior. Input/output, permissions,
failure modes, and physical side effects must be checked per operation.
The new Environment protection flag belongs to this service; its initialization
policy at the hard cut remains open. A deleted Django Environment or DataSource
will not trigger an in-process TS cascade, so unresolved reference behavior
must be specified before catalog lifecycle implementation.

## Stage 1 catalog foundation now implemented

The independent [catalog models](../../api/backend/persistence/models.py)
hold Namespace, MetaTable, time-index specialization, table columns, indexes,
foreign keys, and the Environment protection flag. Django-owned objects are
referenced by UID only. SQL constraints enforce physical identity across
Environments within an Organization, nonempty logical identifier uniqueness
within an Environment, legal state-axis values, and local catalog references.
The default physical schema is represented by an empty string so a uniqueness
constraint applies even when no explicit schema was supplied. This choice is
recorded in [ADR 0002](../adr/0002-independent-catalog.md).
The future DataSource adapter must resolve the effective physical schema
before registration drives any DDL or claims a real physical table.

The internal [catalog repository](../../api/backend/persistence/catalog.py)
currently validates registration identity, rejects a Namespace from a
different Environment, writes time-index metadata with a validated storage
layout, and applies the Environment protection flag. Enabling the flag marks
all existing tables in that Environment protected. Disabling it leaves those
stored per-table flags set; new tables then follow the disabled Environment
flag. Alembic-managed tables remain protected regardless of that flag.
PostgreSQL registration and protection updates take the same Environment
transaction lock to prevent a table from committing with a stale gate value.
This locking still needs a concurrent PostgreSQL integration test.

These catalog repository methods are catalog-only. A separate internal create
use case now checks local edit grants and an injected application operation rule,
then coordinates the journal and PostgreSQL DDL. It does not prove a requesting
actor or implement a data endpoint. Reservation finalization and physical DDL coordination now have partial
implementations; search and the full permission semantics remain open. No
Stage 1 test uses a production DataSource.

The local catalog now stores UID-based direct User and Team grants for each
MetaTable. The [permission concept](../permissions/README.md) describes the
current object predicate and local actor membership. The detail contract
validator and schema-graph route apply that boundary; other operation rules
and API routes remain to implement.

The internal read repository supports visibility-filtered exact UID lookup,
kind and Namespace filters, literal identifier/name search, count-before-page,
and deterministic pagination. These reads require trusted actor facts and do
not yet define the FastAPI wire contract. See the
[authorization concept](../permissions/README.md).

The body-filter query now covers Django's exact/list/contains filter
aliases, Namespace and label predicates, time-index kind, text search, ordering,
and count-before-pagination. It intersects every filter with the local
Organization, Environment, and object-grant predicate before counting. It is
exposed at `POST /meta-tables/filter/`; a public-client test covers hydration,
pagination, Environment scope, and immediate grant revocation. The response
projects catalog-owned Namespace, label, column, index, foreign-key, and
time-index fields. Its nested DataSource value currently carries only stable
UIDs; current display/status fields and the Environment display name are not
available, so exact response parity remains open. Historic
numeric label IDs have no equivalent in this independent UID-owned catalog.

`GET /meta-tables/column-search/` now searches column name, label, and
description case-insensitively within visible tables. It applies the same
catalog filters before count and pagination, then returns the table projection
used by the body filter. A public-client test verifies a matching visible
column, a hidden matching table, and grant revocation. DataSource display and
Environment name hydration remain open for the returned MetaTables.

`PATCH /meta-tables/{uid}/` now serves the public client's metadata edit for
identifier, Namespace name, description, labels, and deletion protection. It
requires the current edit grant and leaves the physical binding untouched.
An Environment protection flag or Alembic management mode keeps deletion
protection enabled even when the patch requests `false`. Namespace assignment
uses the local Namespace catalog, and label replacement uses local label UIDs.
The focused client/API test covers these fields and immediate grant revocation.
The route also accepts a replacement `table_contract`, validates its physical
identity against the registered binding, preserves the time-index columns and
inbound foreign-key targets, and rebuilds the catalog projections. It does not
alter physical DDL. Current DataSource display/status and Environment display
fields remain open.

An internal [PostgreSQL data snapshot](../operations/postgresql_snapshot.md)
now reads bounded pages from the exact catalog-resolved physical table after
the local view predicate and application operation rule. It is not exposed
through HTTP until application-owned admission and its response contract are wired.

An internal [PostgreSQL introspection operation](../operations/postgresql_introspection.md)
also reads the physical shape and persists it only after a second edit-grant,
operation-rule, and physical-binding check. It does not heal the contract or
activate a reserved row.

The internal [schema graph](schema_graph.md) traverses only foreign-key edges
whose source and target tables both pass the local view predicate. A protected
HTTP route exposes the current graph projection.

## Ordinary table deletion

`DELETE /meta-tables/{table_uid}/` follows the mirrored client's ordinary `destroy_by_uid` path. It requires the caller's local edit grant, refuses protected or Alembic-managed tables and tables with inbound catalog foreign keys, and records a `drop_table` operation before obtaining current DataSource material. The physical adapter executes a restrictive PostgreSQL `DROP TABLE IF EXISTS`; the catalog row is removed only after that physical commit and a second check of its binding, protection, and inbound catalog references. A definite physical failure preserves the catalog row and may be retried. An unknown outcome or a changed catalog rule remains in reconciliation state. The original Django ordinary `destroy` action ignored the four optional client query switches; this route does likewise. Cascade deletion remains a separate, unmapped action.

## Managed Alembic finalization checkpoint

`POST /meta-tables/finalize-managed/` now checks local edit grants on every requested UID, validates provider identity, obtains the current granted DataSource, introspects the physical relation, rebuilds the table contract and projections, and activates/protects successful reserved rows. The public-client test covers one physical shape and revocation. This is a partial port: search refresh after activation still needs parity
work. The route handles per-row failures, missing physical tables, the Alembic
version-root guard, foreign keys to default-schema catalog bindings, and
promotion of a reserved base row whose contract declares a time-index profile.
The strict ledger leaves this method open.

## Catalog registration checkpoint

`api.backend.operations.register_catalog.register_catalog_entry` validates a
new relational or time-indexed registration, resolves the DataSource default
schema, writes namespace/label projections, grants the creator local edit
access, and returns an existing editable row idempotently. It is a catalog-only
operation and never drops or creates physical tables. The API routes still need
the application's creation permission rule, external-table physical
verification, and the existing physical-operation journal for managed creation.
The public register, get-or-create, and bulk-create client methods therefore
remain unmapped.
