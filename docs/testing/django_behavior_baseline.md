# Django TS Manager behavior baseline

This is historical source-test evidence for the MetaTables port. Current
client-to-service implementation coverage is tracked in the
[client operation map](../python_package/http_operation_map.md).

The local Django development container ran the following scoped tests on
2026-09-27 with `manage.py test ... --keepdb --noinput` and Django's existing
dedicated test database. No production DataSource was selected.

| Source test modules | Result | Representative behavior established by source and tests |
| --- | --- | --- |
| `test_table_api`, `test_namespace_api`, `test_search` | 72 passed | UID routes and action inventory; list facets and bulk discovery; Namespace filters and propagated grants; quick search, generated search documents, and refresh triggers. Most are mock-backed `SimpleTestCase` cases and do not prove physical SQL. |
| `test_environment_isolation`, `test_time_index_table_updates`, `test_summaries_and_imports`, `test_statistics_and_queries` | 213 passed | Environment-scoped registration and lookup, cross-Environment conflict behavior, update runs and dependencies, summary and import payloads, migration access, and time-index query/statistics contracts. These combine Django test-database cases and mock-backed service cases. |

Together these seven scoped modules establish a representative source baseline
for registration, reads, update state, permissions, search, failures, and
destructive-action routing. They are not the full Django TS suite. New-service
behavior must be tested independently against an isolated catalog and physical
database; this source result cannot clear the parity or deployment gates.
These tests ran against the shared Django development checkout while another
task was changing Connections and TS Manager files. The test totals are focused
current-checkout evidence and must not be treated as a clean run of the pinned
commit.

The old MetaTable `POST filter` action validates a nonempty filter body, applies
its accepted exact/list/contains aliases, then counts before slicing. Its
default limit is 5000. It returns `{count, next: null, previous: null,
results}` using the full `MetaTableSerializer`. The serializer includes a nested
public DataSource, labels, table columns/indexes/foreign keys, schema-management
details, and Environment identity. This breadth is why the current internal
grant-filtered query cannot yet be exposed as a fully compatible public client
operation. See the [request serializer](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/serializers/meta_tables.py#L302),
[action](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/views/meta_tables.py#L790),
and [response serializer](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/serializers/meta_tables.py#L137).

Existing Django tests use Django's test catalog. Physical operations in the
new project use separate disposable `metatables_stage1` and
`metatables_stage1_physical` databases with local-host and exact-database guards.
An old test passing does not authorize destructive parity tests against an
existing physical table. The eventual cutover must retain physical tables and
their rows while discarding only the agreed TS catalog records.
