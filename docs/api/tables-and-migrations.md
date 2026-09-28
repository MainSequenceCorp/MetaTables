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

`execute-operation` accepts PostgreSQL `compiled-sql.v1` statements, bound
parameters, parameter types, and declared catalog table scope. The current payload
allows at most 200 scoped tables and 1,000,000 SQL characters. Row limits default
to 1,000 and are capped at 10,000; statement timeout defaults to 15 seconds and is
capped at 60 seconds. Scope must resolve to one DataSource. Writes require at
least one declared write scope and matching edit access.

These checks authorize declared resources; they do not parse all SQL references
into a complete sandbox. Database privileges constrain undeclared physical
references. The separate raw-query path is read-only, with a 14,000-row cap and
its own `ok/results/error` envelope. Values should remain bound parameters.

## Migration connection

The registry table's `migration-connection` action resolves the DataSource from
that table and validates provider scope and edit access. It returns a temporary
PostgreSQL login, owner-role information, expiry, connection options, and TLS
material for application-table Alembic execution. TTL is bounded to 60–3,600
seconds; CLI defaults to 900 seconds.

The runtime database role must be able to provision the scoped roles and schema
permissions. Credential expiry limits new authentication; it is not a mechanism
for terminating already established database sessions. Client temporary TLS files
are removed after connection use.

Catalog changes, role provisioning, and application DDL cannot share one atomic
transaction. Inspect failed or uncertain operations using the
[recovery guide](../operations/recovery-and-observability.md). The application
provider workflow is separate from the service's own catalog migrations.
