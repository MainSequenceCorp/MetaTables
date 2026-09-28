# Stage 2 public Python interface inventory

Source: `mainsequence-sdk` revision `a91d171ea97bf3d974037a578c53de1262007ff5` on `metatables_removal`.
This is a static source inventory. The new package has copied these names, but behavioral parity and tests remain open.

## Root exports from `mainsequence.meta_tables`

`TracerInstrumentator` plus the following lazy exports map to `metatables`:

| Name | Source module |
| --- | --- |
| `DEFAULT_PLATFORM_MANAGED_PROVISIONING` | `.sqlalchemy_contracts` |
| `AlembicMetaTableMigration` | `.migrations` |
| `AlembicVersionMetaTable` | `.migrations` |
| `PlatformManagedMetaTable` | `.sqlalchemy_contracts` |
| `PlatformTimeIndexMetaTable` | `.sqlalchemy_contracts` |
| `compute_metatable_contract_hash` | `.sqlalchemy_contracts` |
| `POSTGRES_IDENTIFIER_MAX_LENGTH` | `.hashing` |
| `SchemaTableNameParts` | `.schema_names` |
| `BaseConfiguration` | `.time_index_table_updates` |
| `TableDependency` | `.time_index_table_updates` |
| `TimeIndexTableRef` | `.time_index_table_refs` |
| `TimeIndexTableUpdater` | `.time_index_table_updates` |
| `TimeIndexTableUpdateConfig` | `.time_index_table_updates` |
| `build_meta_table_configured_storage_hash` | `.hashing` |
| `build_meta_table_storage_hash` | `.hashing` |
| `bounded_identifier` | `.schema_names` |
| `external_registered_registration_request_from_sqlalchemy_model` | `.sqlalchemy_contracts` |
| `normalize_identifier_part` | `.schema_names` |
| `parse_schema_table_name` | `.schema_names` |
| `DEFAULT_ALEMBIC_VERSION_IDENTIFIER` | `.migrations` |
| `DEFAULT_ALEMBIC_PROVIDER_REFERENCE` | `.migrations` |
| `DEFAULT_ALEMBIC_VERSION_NAMESPACE` | `.migrations` |
| `DEFAULT_ALEMBIC_VERSION_SCHEMA` | `.migrations` |
| `DEFAULT_ALEMBIC_VERSION_TABLE_NAME` | `.migrations` |
| `DEFAULT_ALEMBIC_VERSION_COLUMN_NAME` | `.migrations` |
| `platform_managed_registration_request_from_sqlalchemy_model` | `.sqlalchemy_contracts` |
| `platform_managed_migration_registration_context` | `.sqlalchemy_contracts` |
| `register_external_sqlalchemy_model` | `.sqlalchemy_contracts` |
| `resolve_metatable_identifier` | `.sqlalchemy_contracts` |
| `alembic_config_for_provider` | `.migrations` |
| `apply_mainsequence_migration_role` | `.migrations` |
| `load_alembic_metatable_migration_provider` | `.migrations` |
| `PreparedAlembicMetaTableMigration` | `.migrations` |
| `resolve_alembic_revision_metadata` | `.migrations` |
| `schema_check_constraint_name` | `.schema_names` |
| `schema_foreign_key_name` | `.schema_names` |
| `schema_index_name` | `.schema_names` |
| `schema_primary_key_name` | `.schema_names` |
| `schema_table_name` | `.schema_names` |
| `schema_unique_constraint_name` | `.schema_names` |
| `slugify_identifier` | `.hashing` |
| `sqlalchemy_naming_convention` | `.schema_names` |
| `table_contract_from_sqlalchemy_model` | `.sqlalchemy_contracts` |
| `time_indexed_registration_request_from_sqlalchemy_model` | `.sqlalchemy_contracts` |

## HTTP-facing exports from `mainsequence.client.metatables`

These classes are implemented at `metatables.models` and are also lazily exported from `metatables`:

```text
AlembicManagementRequest
BaseColumnMetaData
BaseUpdateStatistics
ColumnMetaData
TimeIndexTableUpdate
TimeIndexTableUpdateDetails
DataSource
DUCK_DB
LastUpdateIndexTimePayload
LastUpdateMultiIndexStatsPayload
LOCAL_DATA_SOURCE_CLASS_TYPES
TableUpdateRun
ManagedMetaTableFinalizeRequest
ManagedMetaTableFinalizeResponse
ManagedMetaTableFinalizeTableResult
ManagedMetaTableCollectionCreateRow
ManagedTimeIndexMetaTableCollectionCreateRow
MetaTable
MetaTableCascadeDeleteRequest
MetaTableCascadeDeleteResponse
MetaTableCascadeDeletedTimeIndexMetaTable
MetaTableCascadeDeletedMetaTable
MetaTableMigrationConnection
MetaTableMigrationConnectionRequest
MetaTableColumnContract
MetaTableColumnPayload
MetaTableCompiledSQLOperation
MetaTableCompiledSQLDialect
MetaTableCompiledSQLParamstyle
MetaTableCompiledSQLVersion
MetaTableContract
MetaTableForeignKeyPayload
MetaTableIndexPayload
MetaTableManagementMode
MetaTableSchemaManagementMode
MetaTableOperation
MetaTableOperationLimits
MetaTableOperationScope
MetaTableOperationScopeTable
MetaTablePhysicalContract
MetaTableRequestFields
MetaTableRegistrationRequest
SchemaManagementRequest
MetaTableStatementPayload
MetaTableValidateContractRequest
PodDataSource
SessionDataSource
SQLITE
COMPILED_SQL_V1
TableMetaData
TableUpdateNode
TimeIndexMetaTable
TimeIndexedProfile
TimeIndexedProfileBase
TimeIndexedProfileDoesNotExist
TimeIndexMetaTableRegistrationRequest
UpdateBatchResponse
UpdateStatistics
build_last_update_index_time_payload
combine_index_min_max_stats
get_index_progress_chunk_stats
get_session_data_source
request_to_datetime
```

## Public methods declared on HTTP-facing model classes

Method signatures come from the source AST. Inherited methods are tracked separately through `client/base.py`; this list does not prove new-service route coverage.

### `TimeIndexTableUpdate`

```python
def data_source_uid(self)
def get_or_create(cls, **kwargs)
def set_start_of_execution(self, **kwargs)
def set_end_of_execution(self, table_update_run_uid: str, timeout=None, threaded_request=True, **kwargs)
def batch_set_end_of_execution(cls, update_map: dict, timeout=None)
def set_last_update_index_time(cls, output_table, timeout=None)
def set_last_update_index_time_from_update_stats(self, *, global_index_progress: dict[str, Any] | None=None, index_progress: dict[str, Any] | None=None, index_min: dict[str, Any] | None=None, multi_index_stats: dict[str, Any] | None=None, multi_index_column_stats: dict[str, Any] | None=None, timeout=None) -> TimeIndexTableUpdate
def create_table_update_run(cls, *args, **kwargs)
def get_all_dependencies_update_priority(self, timeout=None) -> pd.DataFrame
def clear_dependencies(self, timeout=None) -> dict[str, Any] | None
def get_data_between_dates_from_api(self, *args, **kwargs)
def post_data_frame_in_chunks(cls, serialized_data_frame: pd.DataFrame, chunk_size: int=50000, table_update: TimeIndexTableUpdate=None, data_source: str=None, index_names: list=None, time_index_name: str='timestamp', overwrite: bool=False, column_dtypes_map: Mapping[str, Any] | None=None)
def get_table_updates_and_set_updates(cls, update_nodes: Sequence[UpdateNodeRef], update_details_kwargs: Mapping[str, Any], update_priority_dict: Mapping[str, int] | None)
def connect_update_dependency(self, upstream_update_uid: str)
def connect_table_dependency(self, time_index_meta_table_uid: str, timeout=None)
def upsert_data_into_table(self, data: pd.DataFrame, data_source: DataSource, overwrite: bool, records: Sequence[Any] | None=None)
```

### `TimeIndexTableUpdateDetails`

```python
def patch_for_table_update_uid(cls, table_update_uid: str, *, timeout: int | None=None, **kwargs) -> TimeIndexTableUpdateDetails
```

### `DataSource`

```python
def allows_runtime_reads(self) -> bool
def allows_runtime_writes(self) -> bool
def get_or_create_duck_db(cls, time_out=None, *args, **kwargs)
def create_duckdb(cls, time_out: int | None=None, *, display_name: str | None=None, host_mac_address: str | None=None, **kwargs)
def insert_data_into_table(self, serialized_data_frame: pd.DataFrame, table_update: Any, overwrite: bool, time_index_name: str, index_names: list, grouped_dates: dict, column_dtypes_map: Mapping[str, Any] | None=None)
def insert_data_into_local_table(self, serialized_data_frame: pd.DataFrame, table_update: Any, overwrite: bool, time_index_name: str, index_names: list, grouped_dates: dict)
def get_data_by_time_index(self, table_update: Any, start_date: datetime.datetime | None=None, end_date: datetime.datetime | None=None, great_or_equal: bool=True, less_or_equal: bool=True, columns: list[str] | None=None, dimension_filters: dict[str, list[Any]] | None=None, index_coordinates: list[dict[str, Any]] | None=None, dimension_range_map: list[dict[str, Any]] | None=None) -> pd.DataFrame
def get_earliest_value(self, table_update: Any) -> tuple[pd.Timestamp | None, dict[Any, pd.Timestamp | None]]
```

### `LastUpdateIndexTimePayload`

```python
def to_nested_payload(self) -> dict[str, Any]
```

### `LastUpdateMultiIndexStatsPayload`

```python
def to_payload(self) -> dict[str, Any]
```

### `MetaTable`

```python
def issue_migration_connection(self, request: MetaTableMigrationConnectionRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, **kwargs: Any) -> MetaTableMigrationConnection
def filter_by_body(cls, *, timeout: int | float | tuple[float, float] | None=None, **filters: Any) -> list[MetaTable]
def patch(self, time_out: None | int=None, *args, **kwargs)
def destroy_by_uid(cls, uid: str, *, full_delete_selected: bool=False, full_delete_downstream_tables: bool=False, delete_with_no_table: bool=False, override_protection: bool=False, timeout: int | None=None)
def delete(self, *, full_delete_selected: bool=False, full_delete_downstream_tables: bool=False, delete_with_no_table: bool=False, override_protection: bool=False, timeout: int | None=None)
def delete_with_cascade_by_uid(cls, uid: str, *, confirm_cascade_delete: bool | None=None, delete_referencing_meta_tables: bool=True, delete_referencing_time_index_meta_tables: bool=True, override_schema_management_protection: bool=False, timeout: int | float | tuple[float, float] | None=None) -> MetaTableCascadeDeleteResponse
def delete_with_cascade(self, *, confirm_cascade_delete: bool | None=None, delete_referencing_meta_tables: bool=True, delete_referencing_time_index_meta_tables: bool=True, override_schema_management_protection: bool=False, timeout: int | float | tuple[float, float] | None=None) -> MetaTableCascadeDeleteResponse
def register(cls, request: MetaTableRegistrationRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, **kwargs: Any) -> MetaTable
def bulk_create(cls, rows: Sequence[Mapping[str, Any] | BasePydanticModel], *, timeout: int | float | tuple[float, float] | None=None, on_status: Callable[[str], Any] | None=None) -> list[MetaTable]
def finalize_managed(cls, request: ManagedMetaTableFinalizeRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, on_status: Callable[[str], Any] | None=None, **kwargs: Any) -> ManagedMetaTableFinalizeResponse
def validate_contract(cls, request: MetaTableValidateContractRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, **kwargs: Any) -> dict[str, Any]
def validate_existing_contract(self, request: MetaTableValidateContractRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, **kwargs: Any) -> dict[str, Any]
def introspect(self, *, timeout: int | float | tuple[float, float] | None=None) -> dict[str, Any]
def get_schema_graph(self, *, depth: int=1, include_incoming: bool=False, timeout: int | float | tuple[float, float] | None=None) -> dict[str, Any]
def refresh_table_search_index(self, *, timeout: int | None=None) -> dict[str, Any] | None
def run_query(self, sql: str, *, timeout: int | None=None) -> dict[str, Any]
def column_search(cls, q: str, **filters)
def execute_operation(cls, operation: MetaTableCompiledSQLOperation | Mapping[str, Any], *, timeout: int | float | tuple[float, float] | None=None) -> dict[str, Any]
```

### `MetaTableCompiledSQLOperation`

```python
def default_limits(cls, value)
```

### `PodDataSource`

```python
def set_remote_db(self, *, resolution: CodeRepositoryContext | None=None)
def is_local_duck_db(self)
def is_local_db(self)
def local_db_class_type(self)
def set_local_db(self, *, data_source: DataSource | None=None)
```

### `TimeIndexMetaTable`

```python
def description_search(cls, q: str, *, q_embedding: Sequence[float] | None=None, trigram_k: int=200, embed_k: int=200, w_trgm: float=0.65, w_emb: float=0.35, embedding_model: str='default', **filters)
def time_index_name(self) -> str | None
def index_names(self) -> list[str]
def column_dtypes_map(self) -> dict[str, str]
def get_or_create(cls, **kwargs)
def register(cls, request: TimeIndexMetaTableRegistrationRequest | Mapping[str, Any] | None=None, *, timeout: int | float | tuple[float, float] | None=None, **kwargs: Any) -> TimeIndexMetaTable
def get_data_updates(self, *, timeout: int | None=None) -> UpdateStatistics
def delete_after_date(self, after_date: str | datetime.datetime, *, dimension_filters: dict[str, list[Any]] | None=None, index_coordinates: list[dict[str, Any]] | None=None, dimension_range_map: list[dict[str, Any]] | None=None, timeout: int | None=None) -> dict[str, Any]
def delete_table(self)
def map_columns_to_df(df, column_dtypes_map: dict, time_index_name: str, index_names: list[str]) -> pd.DataFrame
def get_last_observation(self, *, dimension_filters: dict[str, list[Any]] | None=None, index_coordinates: list[dict[str, Any]] | None=None, dimension_range_map: list[dict[str, Any]] | None=None, timeout=None)
def get_data_between_dates_from_api(self, start_date: datetime.datetime=None, end_date: datetime.datetime=None, great_or_equal: bool=None, less_or_equal: bool=None, dimension_filters: dict[str, list[Any]] | None=None, index_coordinates: list[dict[str, Any]] | None=None, dimension_range_map: list[dict[str, Any]] | None=None, columns: list=None)
def get_data_between_dates_from_table_update(cls, table_update_uid: str, start_date: datetime.datetime=None, end_date: datetime.datetime=None, great_or_equal: bool=None, less_or_equal: bool=None, dimension_filters: dict[str, list[Any]] | None=None, index_coordinates: list[dict[str, Any]] | None=None, dimension_range_map: list[dict[str, Any]] | None=None, columns: list=None) -> tuple[pd.DataFrame, TimeIndexMetaTable | None]
```

### `UpdateStatistics`

```python
def model_post_init(self, __context: Any) -> None
def return_empty(cls)
def pretty_print(self)
def identity_values(self)
def get_max_time_in_update_statistics(self)
def is_any_identity_on_fallback_date(self) -> bool
def are_all_identities_on_fallback_date(self) -> bool
def get_columnar_identity_range_map_great_or_equal(self, extra_time_delta: datetime.timedelta | None=None, column_filter: list[str] | None=None)
def get_identity_range_map_great_or_equal(self, extra_time_delta: datetime.timedelta | None=None)
def iter_index_progress_coordinates(self, *, identity_dimensions: Sequence[str]) -> list[tuple[dict[str, Any], Any]]
def get_index_progress_leaf_values(self) -> list[Any]
def get_dimension_range_map_great_or_equal(self, *, identity_dimensions: Sequence[str], extra_time_delta: datetime.timedelta | None=None) -> list[dict[str, Any]]
def get_last_update_for_identity(self, identity_value)
def get_earliest_update_for_identity(self, identity_value)
def filter_identity_level(self, level: int, filters: list)
def update_identity_scope(self, identity_values: list | None, *, init_fallback_date: datetime=None)
def keys(self)
def values(self)
def items(self)
def filter_df_by_latest_value(self, df: pd.DataFrame) -> pd.DataFrame
```

## Remaining inventory work

- Record inherited `BaseObjectOrm` and mixin methods, exception behavior, return serialization, local-data flows, and dynamic import references.
- Map every HTTP method to its independent FastAPI operation before claiming parity.
- Compare actual installed package behavior only in the final test stage requested by the owner.
