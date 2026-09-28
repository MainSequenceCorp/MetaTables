# PostgreSQL time-index tail reads

The internal `api.backend.operations.read_time_index.read_time_index_tail` use
case reads an ordered page from one time-index MetaTable. It requires trusted
actor facts, a local view grant, an application operation decision, an active
table, and its time-index specialization. It obtains the physical table name,
time column, identity dimensions, and selectable columns from the authorized
catalog record. The current DataSource material is fetched from Django only
after that local admission.

The PostgreSQL adapter requires read storage access and
`supports_time_indexed_fetch`. It quotes all identifiers, binds filter values,
and runs one read-only transaction with statement and lock timeouts. It orders
by the time column and then the identity dimensions, ascending for a head read
or descending for a tail read. Projection columns must be present in the
catalog; dimension filters may name only the table's identity dimensions.
The limit is 1–500 rows and the offset is at most 1,000,000. One extra row
reports `has_more` and `next_offset` without a full count. Physical failures
return a safe code without SQL, rows, or credentials.

This slice covers the basic head/tail page and equality-list dimension
filters. Django also supports index coordinates, range maps, date-bounded
queries, latest-per-coordinate reads, and data writes; those remain open.
There is no FastAPI data route yet, and the final response shape may differ
from the Django `get-tail-observations` action. At the Stage 1 test gate,
verify ordered pages, dimension and projection validation, read-only SQL,
capability denial, visibility denial, and physical PostgreSQL behavior in an
isolated synthetic table.

The public client now reaches three time-index reads: `get-last-observation/` returns the latest row per selected dimension coordinate, `get-data-between-dates-from-remote/` returns a bounded page for one visible table, and the collection `get-data-between-dates-from-table-update/` resolves an update UID to its visible output table and includes that table in the response. All three require current local view access before the application requests DataSource material. The physical adapter parameterizes dimension and date predicates, validates projected columns against the catalog, uses a read-only transaction and a statement timeout, and limits coordinate and page size. The client-to-ASGI test covers all three calls and immediate grant revocation. A guarded disposable PostgreSQL adapter test passed; deployed TLS remains open.
