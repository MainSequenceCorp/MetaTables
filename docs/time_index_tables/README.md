# Time-index tables

A TimeIndexTable is one MetaTable catalog identity plus a one-to-one row of
time-index-specific metadata. The generic MetaTable owns physical identity,
Environment, DataSource UID, protection, and table contract. The specialization
records the time column, ordered index columns, versioned storage layout,
cadence, partition strategy, and cached index statistics. This replaces
Django's multi-table inheritance in the new catalog.

The internal registration command validates the
[storage layout](storage_layout.md) against the submitted time column and
index-column names before storing the specialization. The first ordered index
column must be the time column. It does not create a physical table, insert
rows, or apply Timescale policies. An internal [PostgreSQL head/tail read](time_index_tail.md)
now fetches a bounded page from an active physical table after local view and
operation admission. It is not yet exposed through FastAPI. Other physical
operations and their error/retry behavior remain Stage 1 work.

Current implementation: [catalog models](../../api/backend/persistence/models.py),
[registration rules](../../api/backend/domain/catalog_rules.py), and
[focused tests](../../tests/catalog/test_catalog_foundation.py). Historical
source: [Django time-index models](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/b5b1e0b3a78f619f4a9de3756d22058fad59458a/timeseries_orm/tdag/ts_manager/models/time_index_tables.py).

## Catalog update statistics read

`GET /time-index-meta-tables/{uid}/get-stats/` returns the current catalog
`index_stats` as `multi_index_stats` and `multi_index_column_stats` for the
mirrored client's `get_data_updates()` method. The caller needs a current
local view grant on the table; hidden or missing tables return 404. The
client/API test verifies Pydantic `UpdateStatistics` hydration and immediate
grant revocation. This route reads stored statistics only. Physical refresh,
progress merge, and write paths remain open, so a newly registered table can
return empty statistics until those paths are implemented.

`POST /time-index-meta-tables/{table_uid}/delete-after-date/` requires the current local edit grant and a nonempty cutoff or dimension scope. It obtains current release-granted DataSource material after admission, deletes the selected physical suffix and recomputes global/per-coordinate min and max within one physical transaction, then replaces the catalog `index_stats` snapshot while holding the Environment lock. The response reports deleted count, empty state, and authoritative stats. A client-to-ASGI test covers the response, catalog replacement, and immediate grant revocation; a guarded disposable PostgreSQL adapter test passed; catalog-commit failure reconciliation and deployed TLS remain open.
