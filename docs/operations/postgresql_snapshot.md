# PostgreSQL MetaTable data snapshot

The internal `api.backend.operations.read_table.read_table_snapshot` use case
reads a page from one catalog MetaTable. It requires trusted actor facts, a
local view grant, an application operation decision, and an `active` catalog
record. It then fetches the current release-granted DataSource material from
Django. An unresolvable or revoked DataSource stops the operation; no cached
database secret substitutes for the current response.

The physical adapter receives the schema and table name from the authorized
catalog row. It accepts no caller SQL or caller-selected relation. It requires
read storage access, `supports_compiled_select`, and PostgreSQL connection
support. It quotes the relation identifier, binds the `LIMIT` and `OFFSET`
values, and starts a read-only transaction with statement and lock timeouts.
The maximum page is 500 rows and the maximum offset is 1,000,000. It fetches
one extra row to report `has_more`, then rolls back and closes the connection.
Database failures return a machine code without SQL, row data, or credentials.

This use case is internal and has no FastAPI route yet. The trusted User/Team
adapter and local operation rules must be complete before exposing it. The
current Django `run_query` action also accepts caller SQL; its safe scope
semantics need separate design because permission on one table does not, by
itself, authorize reading every table on the same DataSource. This fixed-table
snapshot provides the table-data operation without introducing that broader
SQL capability.

Focused verification at the Stage 1 test gate must cover scope rejection,
inactive and reserved rows, capability denial, identifier quoting, bounded
pagination, read-only transaction enforcement, timeout, and safe errors on an
isolated physical database. No production physical table is a test target.
