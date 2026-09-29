# Tables, queries, and migration operations

## Catalog reads and metadata

Collection filtering returns a grant-filtered page. Detail retrieval, contract
validation, schema graphs, and column search apply the same visibility boundary.
Schema graphs include only visible endpoints, preventing a visible table from
revealing hidden related tables. Supported metadata PATCH fields update catalog
state; label replacement is separate from currently unavailable add/remove-label
actions.

Contract validation is independent of physical execution. Existing-resource
validation requires visibility. Introspection requires appropriate access and a
capable current DataSource; it reflects columns, indexes, constraints, and physical
binding back into catalog projections.

`GET /meta-tables/{uid}/search-document/` serves the Description tab with a
`{"content": "..."}` document built from current catalog identity, description,
columns, indexes, and visible foreign keys. It requires table Reader access and
does not query physical rows or change catalog state. The inherited
`/time-index-meta-tables/{uid}/search-document/` route accepts time-index tables
only. Both spellings also work without the trailing slash, without redirecting.

## Table update pipelines

`GET /meta-tables/{table_uid}/update-graph/` serves the admin table Updates diagram.
The response contains `root_id`, compact `nodes` identified as `table:{uid}` or
`update:{uid}`, and `edges` with `source`, `target`, and `kind`. Registered table
dependencies flow from table to update (`reads`), producers flow from update to
output table (`writes`), and update dependencies flow from upstream to consumer
(`depends_on`). Upstream and downstream traversal is separate, so a shared input
does not pull unrelated sibling producers into the graph.

Only tables the caller can view, and updates with visible output tables, participate.
Hidden nodes cut traversal and never expose their links or metadata. Missing and
hidden roots both return 404; graphs exceeding 500 nodes or 2,000 edges return 409.
This endpoint reads catalog metadata without querying physical rows or changing
execution state. The producer list uses the existing
`GET /time-index-table-updates/?output_table__uid={table_uid}` filter.

## Time-index statistics

`GET /meta-tables/{uid}/stats` serves the table detail Stats tab.
`GET /time-index-meta-tables/{uid}/get-stats/` serves the Python client.
Both routes use the same permission-filtered implementation and return:

```json
{
  "multi_index_stats": {
    "_GLOBAL_": {"min": "2026-01-01T00:00:00Z", "max": "2026-09-29T00:00:00Z"},
    "index_progress": {"SPY": "2026-09-29T00:00:00Z"},
    "index_min": {"SPY": "2026-01-01T00:00:00Z"}
  },
  "multi_index_column_stats": {"price": {"SPY": {"min": 10, "max": 20}}}
}
```

Each field is an object or `null` when no statistics have been stored; explicitly
stored empty objects remain `{}`. Additional stored statistics keys and nested
index coordinates are preserved. Reads return catalog statistics without querying
the physical table, recalculating bounds, or changing stored progress.
Missing, hidden, and relational tables return the same 404 response. A table Reader
grant is sufficient; writes are not required. The `/stats/` spelling is also accepted
without redirecting.

## Registration and finalization

Low-level `register` supports explicit ownership/provisioning intent. Collection
creation reserves Alembic-managed resources. Ordinary Python authoring uses
providers instead of handcrafting those requests.

The API distinguishes server-created physical names in `backend_managed` mode
from authored names in Alembic reservations and external registrations. It checks
scope, duplicate physical identity, logical identifiers, and compatible lifecycle
before accepting a binding.

`finalize-managed` reconciles requested provider-scoped rows with physical state.
The response reports each table separately; failures may coexist with successes.
Only successful reconciliation makes a reserved binding active.

## SQL execution

`POST /meta-tables/execute-operation/` accepts `compiled-sql.v1`, a
`data_source_uid`, the runtime dialect, SQL text, bound parameters, optional
parameter types and limits. It accepts at most 1,000,000 SQL characters. Row limits
default to 1,000 and are capped at 10,000; time limits default to 15 seconds and are
capped at 60 seconds. `operation="select"` selects read mode; the other operation
labels select write mode. They do not classify SQL.

`POST /meta-tables/run-query/` accepts `{"data_source_uid": "…", "sql": "…"}` and
optional `limits`. It uses the same restricted execution path in read mode and
returns the `ok/results/truncated/max_rows/row_count/error` success envelope. Errors
use the standard HTTP error contract. The inherited TimeIndexMetaTable routes
follow the same contract.

Requests declare no table scope. The API submits SQL unchanged through the selected
backend's restricted identity. Native table privileges, or SQLite's engine
callback, enforce all reads and writes, including CTEs and subqueries. Setup and
schema operations establish safeguards before queries are admitted. Views cannot
be registered, elevated routines cannot provide an escape, and cascading foreign
keys are not supported on registered PostgreSQL/MySQL/MSSQL tables. Result pages
are fetched from the cursor without rewriting the statement.

See [ADR 0007](../adr/api/0007-database-enforced-table-access.md) for engine protocol
differences, including SQL Server batch transaction semantics and active cancellation.

## Migration connection

`POST /meta-tables/{uid}/migration-connection/` checks Writer access and then
returns 409 `direct_migration_connections_disabled`. It issues no database role,
URI, password, or SQLite connection. Local and hosted use the same restriction.
Deployment-approved Alembic providers run through `POST /application-migrations/upgrade/`
with `{"provider": "market-tutorial"}`. The alias is resolved from API deployment
configuration, not imported from request input. The API reserves compatible rows,
requires Writer access, upgrades to the provider head on its active runtime database,
and finalizes contracts. Responses include DataSource UID, revision, migration status,
and per-table results. Unversioned physical tables and uncertain journal outcomes
require reconciliation. General client-side Alembic execution remains unavailable. Admin-run packaged system migrations
remain available through Settings. See [ADR 0002](../adr/api/0002-application-administration-and-table-ownership.md).
