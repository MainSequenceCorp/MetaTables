# Stage 2 HTTP method to service operation map

Source: `mainsequence-sdk` revision `a91d171ea97bf3d974037a578c53de1262007ff5`.
This is a static call-site inventory, not a parity claim. Existing methods call Django-style actions; the running FastAPI service exposes its implemented surface at `GET /openapi.json` (`/api/openapi.json` through the local Vite proxy). The constants route has no equivalent method in this HTTP model file.

| HTTP model | Python method | Explicit action or URL construction | New-service status |
| --- | --- | --- | --- |
| `DataSource` | `get_or_create_duck_db` | `manual URL / inherited request` | Django platform/local-data behavior; not a TS service route |
| `MetaTable` | `issue_migration_connection` | `migration-connection` | unmapped to new API |
| `MetaTable` | `filter_by_body` | `filter` | public-client test reaches `POST /meta-tables/filter/`; nested DataSource and Environment display fields remain open, so phase ledger stays unmapped |
| `MetaTable` | `patch` | `manual URL / inherited request` | public-client test reaches `PATCH /meta-tables/{table_uid}/` for metadata and validated table-contract replacement; full nested response parity remains open, so phase ledger stays unmapped |
| `MetaTable` | `destroy_by_uid` | `manual URL / inherited request` | public-client test: `DELETE /meta-tables/{table_uid}/`; local edit grant, protection and inbound-reference gates, restrictive physical DROP, and the existing operation journal; confirmed physical failure can be retried |
| `MetaTable` | `delete_with_cascade_by_uid` | `manual URL / inherited request` | unmapped to new API |
| `MetaTable` | `register` | `register` | unmapped to new API |
| `MetaTable` | `bulk_create` | `manual URL / inherited request` | unmapped to new API |
| `MetaTable` | `finalize_managed` | `finalize-managed` | public-client test reaches `POST /meta-tables/finalize-managed/` and reconciles a reserved Alembic table from physical columns; full batch error, time-index promotion, and search-refresh parity remain open, so the ledger stays unmapped |
| `MetaTable` | `validate_contract` | `validate-contract` | candidate: `POST /meta-tables/validate-contract` |
| `MetaTable` | `validate_existing_contract` | `validate-contract` | client-to-service test: `POST /meta-tables/{table_uid}/validate-contract` |
| `MetaTable` | `introspect` | `introspect` | client-to-service test: `POST /meta-tables/{table_uid}/introspect/` |
| `MetaTable` | `get_schema_graph` | `manual URL / inherited request` | client-to-service test: `GET /meta-tables/{table_uid}/schema-graph` |
| `MetaTable` | `refresh_table_search_index` | `manual URL / inherited request` | unmapped to new API |
| `MetaTable` | `run_query` | `manual URL / inherited request` | unmapped to new API |
| `MetaTable` | `column_search` | `manual URL / inherited request` | public-client test reaches `GET /meta-tables/column-search/` with grant-filtered count/results; full nested response parity remains open, so phase ledger stays unmapped |
| `MetaTable` | `execute_operation` | `execute-operation` | unmapped to new API |
| `TimeIndexTableUpdate` | `get_or_create` | `manual URL / inherited request` | public-client test reaches `POST /time-index-table-updates/get-or-create/` and hydrates local details/labels plus a source-code reference; actual source-file storage remains open, so phase ledger stays unmapped |
| `TimeIndexTableUpdate` | `set_start_of_execution` | `manual URL / inherited request` | client-to-service test: `PATCH /time-index-table-updates/{update_uid}/set-start-of-execution/` |
| `TimeIndexTableUpdate` | `set_end_of_execution` | `manual URL / inherited request` | client-to-service test: `PATCH /time-index-table-updates/{update_uid}/set-end-of-execution/`; nested response parity remains open |
| `TimeIndexTableUpdate` | `batch_set_end_of_execution` | `manual URL / inherited request` | client-to-service test: `PATCH /time-index-table-updates/batch-set-end-of-execution/` |
| `TimeIndexTableUpdate` | `set_last_update_index_time` | `manual URL / inherited request` | public-client test: `GET /time-index-table-updates/{table_uid}/set-last-update-index-time/`; a guarded disposable PostgreSQL adapter test passed; deployed DataSource verification remains open |
| `TimeIndexTableUpdate` | `set_last_update_index_time_from_update_stats` | `manual URL / inherited request` | client-to-service test: `POST /time-index-table-updates/{update_uid}/set-last-update-index-time-from-update-stats/`; nested response parity remains open |
| `TimeIndexTableUpdate` | `create_table_update_run` | `manual URL / inherited request` | client-to-service test: `POST /table-update-runs/` |
| `TimeIndexTableUpdate` | `get_all_dependencies_update_priority` | `manual URL / inherited request` | client-to-service test: `GET /time-index-table-updates/{update_uid}/get-all-dependencies-update-priority/` |
| `TimeIndexTableUpdate` | `clear_dependencies` | `manual URL / inherited request` | client-to-service test: `DELETE /time-index-table-updates/{update_uid}/dependencies/` |
| `TimeIndexTableUpdate` | `post_data_frame_in_chunks` | `manual URL / inherited request` | public-client test: `POST /time-index-table-updates/{update_uid}/insert-data-into-table/`; guarded disposable PostgreSQL test covers overwrite and statistics; deployed DataSource verification remains open |
| `TimeIndexTableUpdate` | `get_table_updates_and_set_updates` | `manual URL / inherited request` | public-client test: `POST /time-index-table-updates/get-table-updates-and-set-updates/` with atomic local edit admission and state response |
| `TimeIndexTableUpdate` | `connect_update_dependency` | `manual URL / inherited request` | client-to-service test: `POST /time-index-table-updates/{update_uid}/update-dependencies/` |
| `TimeIndexTableUpdate` | `connect_table_dependency` | `manual URL / inherited request` | client-to-service test: `POST /time-index-table-updates/{update_uid}/table-dependencies/` |
| `TimeIndexTableUpdateDetails` | `patch_for_table_update_uid` | `manual URL / inherited request` | client-to-service test: `PATCH /time-index-table-update-details/{update_uid}/` |
| `TimeIndexMetaTable` | `description_search` | `manual URL / inherited request` | unmapped to new API |
| `TimeIndexMetaTable` | `get_or_create` | `manual URL / inherited request` | unmapped to new API |
| `TimeIndexMetaTable` | `register` | `manual URL / inherited request` | unmapped to new API |
| `TimeIndexMetaTable` | `get_data_updates` | `manual URL / inherited request` | client-to-service test: `GET /time-index-meta-tables/{table_uid}/get-stats/` |
| `TimeIndexMetaTable` | `delete_after_date` | `manual URL / inherited request` | public-client test: `POST /time-index-meta-tables/{table_uid}/delete-after-date/`; a guarded disposable PostgreSQL adapter test passed |
| `TimeIndexMetaTable` | `get_last_observation` | `manual URL / inherited request` | public-client test: `POST /time-index-meta-tables/{table_uid}/get-last-observation/`; a guarded disposable PostgreSQL adapter test passed |
| `TimeIndexMetaTable` | `get_data_between_dates_from_api` | `manual URL / inherited request` | public-client test: `POST /time-index-meta-tables/{table_uid}/get-data-between-dates-from-remote/`; a guarded disposable PostgreSQL adapter test passed |
| `TimeIndexMetaTable` | `get_data_between_dates_from_table_update` | `manual URL / inherited request` | public-client test: `POST /time-index-meta-tables/get-data-between-dates-from-table-update/`; a guarded disposable PostgreSQL adapter test passed |

Inherited `BaseObjectOrm` CRUD/filter methods, client-side local DataSource paths, and the rest of the 84 declared public model methods require separate review. The copied client keeps its Python surface, but TS HTTP models currently fail before sending requests because their new-service transport is not configured. Map and verify each method after Stage 1 routes/auth are complete; do not infer compatibility from similar action names.
