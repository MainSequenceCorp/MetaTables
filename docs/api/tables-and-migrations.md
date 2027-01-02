# Tables, queries, and migration operations

## Catalog reads and metadata

Collection filtering returns a grant-filtered page. Detail retrieval, contract
validation, schema graphs and column search apply the same visibility boundary.
Schema graphs include only visible endpoints, preventing a visible table from
revealing hidden related tables. Supported metadata PATCH fields update catalog
state; label replacement is separate from currently unavailable add/remove-label
actions.

A table document carries `namespace`, the one the table is in, or null, with its
`namespace_uid` ([ADR 0042](../adr/api/0042-a-namespace-is-a-database-schema.md)). The
`namespace`, `namespace__in`, `namespace__contains`, `namespace_uid` and `namespace_uid__in`
filters match the tables of such a namespace; `namespace__isnull=true` matches tables in none.
`PATCH` does not accept a namespace.

`physical_schema` and `physical_table_name` are where the table is stored. On a hosted engine
the schema is the namespace. On SQLite the schema is `public` and the name starts with the
namespace, as in `ledger__account`; there the filter `physical_table_name=account` finds it as
well, so a lookup by `namespace` and `physical_table_name` works on every engine.
`data_source.class_type` tells the engine.

Contract validation is independent of physical execution. Existing-resource
validation requires visibility. Introspection requires appropriate access and a
capable current DataSource; it reflects columns, indexes, constraints, and physical
binding back into catalog projections.

## Search

MetaTables has no search of its own ([ADR 0038](../adr/api/0038-auto-ontology-deployed-with-the-api.md)).
`GET /meta-tables/column-search/?q=` lists the visible tables that have a column
whose name contains `q`, and the list filters narrow by name, namespace and label.

The deployment workflow runs [Auto Ontology](https://github.com/NVIDIA/auto-ontology) beside
the API ([how to set it up](../operations/hosted-runtime.md#search-with-auto-ontology)). The
API then serves these routes:

| Route | Returns |
| --- | --- |
| `GET /ontology/status/` | `{"deployed": true}` or `false`. Always answers. |
| `GET /ontology/search/?q=&limit=` | Visible tables whose name, column, description, business term or synonym contains `q`, each with `matched_columns` and `terms`. A substring match, not a ranking by meaning. |
| `GET /ontology/terms/?q=&limit=` | Business terms whose name contains `q`, each with the tables the caller can see. A term with no visible table is not shown. |
| `GET /ontology/deep-search/?question=` | The SQL Auto Ontology writes for a question and the visible tables it reads. Takes tens of seconds. |
| `GET`, `PUT`, `DELETE /ontology/model/` | Admins only. The AI subscription questions use: `{"model": {"provider", "model", "credential_uid", "name"}, "workload_user_uid"}`, or `"model": null`. |

In a deployment without Auto Ontology all but the first answer `501` with
`{"code": "ontology_not_deployed"}`. When Auto Ontology does not answer they return
`502` with `{"code": "ontology_unavailable"}` and the reason. So does a deep search when no AI
subscription is chosen, or when the chosen one fails; the other routes need none.

`PUT /ontology/model/` takes `provider`, `model` and `credential_uid`: a model provider credential on
the platform that the User `workload_user_uid` may already use. The Admin gives that permission
before it calls the route. Auto Ontology tries the model first; when that fails the route answers
`422` with `{"code": "ontology_model_refused"}` and the reason, and the earlier choice stays. An Auto
Ontology outside the deployment has a model of its own, and the route answers `409`
`{"code": "ontology_model_elsewhere"}`
([what is sent and who pays](../operations/hosted-runtime.md#answer-questions-with-an-ai-subscription)).

Auto Ontology can be asleep. A route then starts it, waits until it is ready and answers as
usual, so the first search after a quiet period takes longer. When it is not ready within 110
seconds, or is expected to need more time than the caller has left, the route answers `503` with
`{"code": "ontology_starting"}` and a `Retry-After` header: ask again after that many seconds.

Access is applied by MetaTables. A result is mapped to a MetaTable by its physical
schema and table name and kept only when the caller can see that table. Deep search
never returns rows or prose from Auto Ontology: run its SQL through
`/meta-tables/run-query/`, which runs it with the caller's own access. SQL that names a
table the caller cannot see is withheld (`"answered": false`).

After a table's metadata is committed, the API sets the description of the table and
of its columns on Auto Ontology's catalog. A table Auto Ontology has not read yet is
skipped, and sent by the daily refresh.

A table's `concept_name` and `example_queries` come from its model
([ADR 0041](../adr/api/0041-a-project-declares-its-concepts-in-code.md)). Each time
`POST /meta-tables/finalize-managed/` finalizes a provider's tables, the API sends that
provider's concepts to Auto Ontology in the background, also when nothing changed. The request
never waits for it or fails because of it. An outage is tried again for about 20 minutes; a
refused concept or example is logged by the API with its tables and the reason. The daily
refresh sends them again. Concepts are sent only for PostgreSQL and TimescaleDB, which are what
Auto Ontology reads here.

## Import and bounded relation reads

`GET /data-sources/{source_uid}/relations/` lists the visible tables and views in
the configured default schema, or the optional `physical_schema` query parameter.
It returns the canonical schema and each relation's name, kind, existing
`meta_table_uid`, `importable` flag and `blocked_reason`. This administrator-only
read discovers names without reflecting every column or changing the catalog.
Discovery is bounded by the shared deadline and 8 MiB response limit, but not by
the import operation's 200-relation batch limit.

`POST /meta-tables/import-from-data-source/` accepts a registered `data_source_uid`,
optional `physical_schema`, `relation_names`, `exclude_relation_names`, `include_views`,
`follow_foreign_keys`, `refresh_existing`, `dry_run`, and `strict`.
Preview and strict mode default to true. Discovery/import requires an active
administrator; refreshing existing rows also requires `tables.update` on them.
The result separates planned changes, committed changes, relation failures,
warnings, stale visibility, and runtime read-admission status.

Import discovers the schema once for planning and reflects the selection in
batches on a shared read connection, including any foreign-key expansion.
Before saving, it rechecks the selected metadata in one fresh batch. SELECT
permission checks return zero rows; external import does not read application
data. The 60-second request deadline and 200-relation limit still apply.

`POST /meta-tables/{table_uid}/read/` accepts `columns`, typed `filters`, `order_by`,
`limit`, `offset`, and `statement_timeout_ms`. It returns `rows`, `columns`,
`has_more`, `limit`, and `offset`. `tables.get_data` authorizes each request.
Only registered columns can be selected, and values are bound parameters.
Non-runtime sources use their stored account for this generated SELECT; arbitrary
SQL and managed mutations retain the runtime source restriction. No external
DDL, DML, permission initialization, role creation, or grants are performed.

`POST /meta-tables/{table_uid}/introspect/` refreshes imported definitions and
projections and needs `tables.update`. See the [import guide](../client/register-existing-tables.md)
for limits, lifecycle, views, Python calls and Vite navigation.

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
index coordinates are preserved. `index_progress` and `index_min` nest one level per
identity dimension, keyed by each value's JSON form whatever the engine stores: a
UUID's canonical text, `true` or `false`, `null`, a number, an ISO 8601 date, or a
timestamp in UTC as ISO 8601 with `Z`. Reads return catalog statistics without querying
the physical table, recalculating bounds, or changing stored progress.
Missing, hidden, and relational tables return the same 404 response. `tables.get_data`
(`data_viewer`) is sufficient; writes are not required. The `/stats/` spelling is also accepted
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

A registration or reservation carries `namespace`, the schema the new table is created in. The
caller needs `tables.create` on it. A missing namespace is created, and its schema with it, in
the same transaction; MySQL commits when it creates a database, so there a retry completes it.
The request names the table as on a hosted engine, `physical_schema="ledger"` and
`physical_table_name="account"`, also when the runtime is SQLite. `physical_schema` may be left
out, but not name anything else than the namespace. A schema that exists and that MetaTables
did not create is refused.

An external registration takes its namespace from the schema the table is in, and MetaTables
never creates or changes that schema.

`authored_metadata[uid].cadence` is the cadence a time-index model declares: an
interval token such as `1d`, or null when it declares none, which clears the stored
one. The client sends the field only when it differs from the catalog; without it,
finalization keeps the stored cadence. An API before 0.1.74 refuses the field with
422, so deploy the API before applications upgrade with a 0.1.74 client.

## SQL execution

`POST /meta-tables/execute-operation/` accepts `compiled-sql.v1`, a
`data_source_uid`, the runtime dialect, SQL text, bound parameters, optional
parameter types and limits. It accepts at most 1,000,000 SQL characters. Row limits
default to 1,000 and are capped at 10,000; time limits default to 15 seconds and are
capped at 60 seconds. `operation="select"` selects read mode; the other operation
labels select write mode. They do not classify SQL.

`POST /meta-tables/execute-transaction/` accepts the same fields with `statements`,
a list of 1 to 32 statements, in place of `statement`, and a write operation
(`insert`, `update`, `delete` or `upsert`). Each statement may add `expect_rows`
(an exact count or `"at_least_one"`) and a `label`. The API runs them in order in
one write transaction, commits after the last and rolls back on any error. It
returns the last statement's rows in the `execute-operation` shape; the limits cover
the whole list. Its errors:

| Status | Code | When |
| --- | --- | --- |
| 400 | `compiled_sql_database_error` | A statement failed in the database; the body adds `statement_index` and `label`. |
| 400 | `compiled_sql_transaction_ended` | Caller SQL ended or controlled the API's transaction (PostgreSQL). |
| 400 | `sql_deadline_exceeded` | The list ran past its time limit. |
| 409 | `compiled_sql_guard_failed` | A statement missed `expect_rows`; the body adds `statement_index`, `label`, `expect_rows` and `row_count`. |
| 422 | `compiled_sql_statement_list_unsupported` | The DataSource is MySQL or SQL Server. |
| 422 | `compiled_sql_dialect_mismatch` | A statement's dialect or paramstyle differs from the DataSource's. A client before 0.1.71 compiles SQLite with named parameters; install the API's version. |
| 422 | (request validation) | A read operation, an empty or longer list, or an invalid `expect_rows`. |

See [ADR 0026](../adr/api/0026-atomic-statement-lists.md).

A write through either route answers with `index_statistics`: the UID of each
time-index table the engine reports the write changed, and that table's stored
statistics as of the response. MySQL and SQL Server cannot tell, so there it lists
every time-index table the caller may write. `rebuilt` means they
were rebuilt from the table's rows, as after a chunk insert. Otherwise they stayed as
they were, and the value says why: `too_many_index_coordinates` (more than 10,000),
`not_readable` (the caller cannot read the table; only a foreign key's action wrote
it) or `reconciliation_required` (the rebuild or catalog write failed after the
commit). The write stands in every case, and a table without stored statistics is
not listed. On the local runtime the statistics commit with the write; elsewhere the
API rebuilds them after the commit, under the table's catalog lock.

`POST /meta-tables/run-query/` accepts `{"data_source_uid": "…", "sql": "…"}` and
optional `limits`. It uses the same restricted execution path in read mode and
returns the `ok/results/truncated/max_rows/row_count/error` success envelope. Errors
use the standard HTTP error contract. The inherited TimeIndexMetaTable routes
follow the same contract.

Requests declare no table scope. The API submits SQL unchanged through the selected
backend's restricted identity. Native table privileges, or SQLite's engine
callback, enforce all reads and writes, including CTEs and subqueries. Setup and
schema operations establish safeguards before queries are admitted. Imported views
are read-only and validated by the engine adapter; elevated routines cannot provide
an escape, and cascading foreign
keys are not supported on registered PostgreSQL/MySQL/MSSQL tables. Result pages
are fetched from the cursor without rewriting the statement.

See [ADR 0007](../adr/api/0007-database-enforced-table-access.md) for engine protocol
differences, including SQL Server batch transaction semantics and active cancellation.

## Migration connection

`POST /meta-tables/{uid}/migration-connection/` validates the provider identity,
`tables.migrate` on its catalog tables and the selected DataSource's write availability.
It returns the configured runtime connection (`uri`, dialect, TLS material, default
schema, DataSource UID and provider table UIDs). A supervised runtime also returns a
lease that the client releases after migration and finalization. Responses use
`Cache-Control: no-store`; callers must keep connection material private.

The client loads its application provider and executes Alembic in its own process.
The database login's existing privileges govern DDL. The API creates no migration
roles, imports no application Python code and accepts no uploaded revisions.
Catalog grants protect connection admission and catalog operations; they do not
sandbox a direct database connection. `ttl_seconds` remains accepted for compatibility
but does not expire the configured database login.

After execution, the client closes its database connection and calls
`finalize-managed` with actual revision IDs (or explicit null at base). Finalization
reconciles physical contracts, dropped provider tables and SQL permission projections.
The client finalizes at most 10 tables per request, the Alembic version table first,
so each request holds the catalog lock briefly and finishes within the hosted request
limit. Tables are inspected before the lock is taken, so a slow inspection does not hold
up other requests. A table whose catalog entry keeps changing during its inspection fails
with `table_changed_during_inspection`. If a run stops partway or reports that error,
rerunning it finalizes the tables that are left.
The former `/application-migrations/upgrade/` endpoint and provider allowlist are
removed. MetaTables system migrations run in the hosted deployment's migration Job,
or through Settings in Local mode. See
[ADR 0013](../adr/api/0013-application-owned-migrations.md).
