# Query and mutate

Storage operations use the MetaTables API. The caller needs the appropriate
table grant, the source must be available for the requested read/write mode, and
its capabilities must permit the operation.

## Parameterized SQL

Use `metatables.compiled_sql.v1.compile_sqlalchemy_statement(...)` to compile a
SQLAlchemy Core statement with bound parameters and explicit MetaTable scope.
[The query example](../examples/query.py) selects account rows by name:

```python
from examples.query import find_accounts

result = find_accounts("account-table-uuid", "Savings")
```

The compiler discovers the effective API dialect: PostgreSQL uses `pyformat`
parameters and SQLite uses named parameters. The `compiled-sql.v1` payload
includes that dialect and each scoped table's read/write access. The API rejects
a dialect mismatch before execution. For offline compilation, pass `dialect=`
explicitly. Use `dialect_insert` from the same module for dialect-aware upserts. The API checks those table grants
and rejects scopes spanning multiple DataSources. Temporal parameters carry type
information so values have an unambiguous wire representation.

Declared scope is an authorization input, not a complete SQL sandbox. Execution
does not prove that every SQL reference is listed in the scope. Database-role
privileges and server operation limits constrain the actual SQL. Do not use this
interface to execute untrusted arbitrary SQL on a privileged connection.

`run_query(...)` is a read-only SQL path and applies its own validation and limits.
Compiled insert/update/upsert/delete operations require write access. Use bound
parameters rather than interpolating user values into SQL strings.

## Metadata and search

`MetaTable.filter_by_body(...)` supports catalog filtering and pagination.
`MetaTable.column_search(...)` searches column metadata within visible tables.
Description/vector search and explicit search-index refresh are currently
unavailable. The CLI's `time-index-table search` defaults to column search.

`table.patch(labels=[...], description=...)` updates supported metadata. The
inherited separate add/remove-label and grant-action methods have no public route.
See [capabilities](../reference/capabilities.md) before using generic inherited
resource methods.

## Time-index deletion

For updater output, use `TimeIndexMetaTable.delete_after_date(...)` rather than
arbitrary SQL deletion. The cutoff is inclusive. Dimension filters select values;
`index_coordinates` selects complete coordinate streams. For example:

```python
from metatables import TimeIndexMetaTable

table = TimeIndexMetaTable.get_by_uid("balance-table-uuid")
table.delete_after_date(
    "2026-01-03T00:00:00Z",
    dimension_filters={"account_uid": ["account-uuid"]},
)
```

A `None` cutoff is allowed only with explicit dimension or coordinate scope.
`delete_after_date(None)` without scope is rejected. Physical deletion is followed
by recalculation of progress statistics; partial/uncertain failures require
inspection rather than assuming the previous client statistics remain current.
