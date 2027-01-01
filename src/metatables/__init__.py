"""Public MetaTables package with lazy client and authoring exports."""

from __future__ import annotations

from importlib import import_module

_LAZY_IMPORTS = {
    "DataSourceResolutionError": (".contracts.runtime", "DataSourceResolutionError"),
    "EncryptedString": (".models.encryption", "EncryptedString"),
    "EncryptionError": (".models.encryption", "EncryptionError"),
    "decrypt_values": (".models.encryption", "decrypt_values"),
    "configure_local_client": (".local.connection", "configure_local_client"),
    "api_endpoint_scope": (".client.endpoint", "api_endpoint_scope"),
    "resolve_api_endpoint": (".client.endpoint", "resolve_api_endpoint"),
    "ApiResolutionError": (".client.endpoint", "ApiResolutionError"),
    "ApiReadinessTimeout": (".client.endpoint", "ApiReadinessTimeout"),
    "ApiStartingError": (".client.endpoint", "ApiStartingError"),
    "reset_api_endpoint": (".client.endpoint", "reset_api_endpoint"),
    "RuntimeContext": (".contracts.runtime", "RuntimeContext"),
    "get_runtime_context": (".client.runtime_context", "get_runtime_context"),
    "use_runtime_context": (".client.runtime_context", "use_runtime_context"),
    # The dtype tokens a column is registered with, and the mapping to them (#160).
    "DATE": (".models.dtype_codec", "DATE"),
    "TIMESTAMP_TZ": (".models.dtype_codec", "TIMESTAMP_TZ"),
    "LOCAL_DATETIME_NAIVE": (".models.dtype_codec", "LOCAL_DATETIME_NAIVE"),
    "STRING": (".models.dtype_codec", "STRING"),
    "UUID_TOKEN": (".models.dtype_codec", "UUID_TOKEN"),
    "JSON": (".models.dtype_codec", "JSON"),
    "JSONB": (".models.dtype_codec", "JSONB"),
    "BOOL": (".models.dtype_codec", "BOOL"),
    "INT16": (".models.dtype_codec", "INT16"),
    "INT32": (".models.dtype_codec", "INT32"),
    "INT64": (".models.dtype_codec", "INT64"),
    "FLOAT32": (".models.dtype_codec", "FLOAT32"),
    "FLOAT64": (".models.dtype_codec", "FLOAT64"),
    "NUMERIC": (".models.dtype_codec", "NUMERIC"),
    "sqlalchemy_type_to_token": (".models.dtype_codec", "sqlalchemy_type_to_token"),
    "Keyring": (".models.encryption", "Keyring"),
    "set_keyring_source": (".models.encryption", "set_keyring_source"),
    "forget_keyrings": (".models.encryption", "forget_keyrings"),
    "encrypt_value": (".models.encryption", "encrypt_value"),
    "decrypt_value": (".models.encryption", "decrypt_value"),
    "column_context": (".contracts.envelope", "column_context"),
    "is_envelope": (".contracts.envelope", "is_envelope"),
    "TransferDeadlineError": (".contracts.transfer", "TransferDeadlineError"),
    "TransferLimitError": (".contracts.transfer", "TransferLimitError"),
    "TransferRetryExhausted": (".contracts.transfer", "TransferRetryExhausted"),
    "TransferConflictError": (".contracts.transfer", "TransferConflictError"),
    "TransferConstraintError": (".contracts.transfer", "TransferConstraintError"),
    "TransferOutcomeUnknown": (".contracts.transfer", "TransferOutcomeUnknown"),
    "TransferWriteError": (".contracts.transfer", "TransferWriteError"),
    "running_server": (".local.connection", "running_server"),
    "read_development_client": (".local.connection", "read_development_client"),
    "publish_development_client": (".local.connection", "publish_development_client"),
    "clear_development_client": (".local.connection", "clear_development_client"),
    "server_file": (".local.connection", "server_file"),
    "local_storage_root": (".local.files", "local_storage_root"),
    "process_lock": (".local.files", "process_lock"),
    "get_runtime_status": (".client.runtime", "get_runtime_status"),
    "initialize_runtime": (".client.runtime", "initialize_runtime"),
    "upgrade_application": (".client.runtime", "upgrade_application"),
    "DEFAULT_PLATFORM_MANAGED_PROVISIONING": (
        ".models.sqlalchemy_contracts",
        "DEFAULT_PLATFORM_MANAGED_PROVISIONING",
    ),
    "AlembicMetaTableMigration": (".migrations", "AlembicMetaTableMigration"),
    "AlembicVersionMetaTable": (".migrations", "AlembicVersionMetaTable"),
    "PlatformManagedMetaTable": (".models.sqlalchemy_contracts", "PlatformManagedMetaTable"),
    "PlatformTimeIndexMetaTable": (".models.sqlalchemy_contracts", "PlatformTimeIndexMetaTable"),
    "compute_metatable_contract_hash": (
        ".models.sqlalchemy_contracts",
        "compute_metatable_contract_hash",
    ),
    "POSTGRES_IDENTIFIER_MAX_LENGTH": (".models.hashing", "POSTGRES_IDENTIFIER_MAX_LENGTH"),
    "SchemaTableNameParts": (".models.schema_names", "SchemaTableNameParts"),
    "BaseConfiguration": (".updaters", "BaseConfiguration"),
    "TableDependency": (".updaters", "TableDependency"),
    "TimeIndexTableRef": (".updaters.time_index_table_refs", "TimeIndexTableRef"),
    "TimeIndexTableUpdater": (".updaters", "TimeIndexTableUpdater"),
    "run_updaters": (".updaters.runner", "run_updaters"),
    "UpdaterOutcome": (".updaters.runner", "UpdaterOutcome"),
    "UpdatersFailedError": (".updaters.runner", "UpdatersFailedError"),
    "NodeResources": (".updaters.job_mode", "NodeResources"),
    "run_updater_node": (".updaters.job_mode", "run_updater_node"),
    "TimeIndexTableUpdateConfig": (
        ".updaters",
        "TimeIndexTableUpdateConfig",
    ),
    "build_meta_table_configured_storage_hash": (
        ".models.hashing",
        "build_meta_table_configured_storage_hash",
    ),
    "build_meta_table_storage_hash": (".models.hashing", "build_meta_table_storage_hash"),
    "bounded_identifier": (".models.schema_names", "bounded_identifier"),
    "external_registered_registration_request_from_sqlalchemy_model": (
        ".models.sqlalchemy_contracts",
        "external_registered_registration_request_from_sqlalchemy_model",
    ),
    "normalize_identifier_part": (".models.schema_names", "normalize_identifier_part"),
    "parse_schema_table_name": (".models.schema_names", "parse_schema_table_name"),
    "DEFAULT_ALEMBIC_VERSION_IDENTIFIER": (
        ".migrations",
        "DEFAULT_ALEMBIC_VERSION_IDENTIFIER",
    ),
    "DEFAULT_ALEMBIC_PROVIDER_REFERENCE": (
        ".migrations",
        "DEFAULT_ALEMBIC_PROVIDER_REFERENCE",
    ),
    "DEFAULT_ALEMBIC_VERSION_NAMESPACE": (
        ".migrations",
        "DEFAULT_ALEMBIC_VERSION_NAMESPACE",
    ),
    "DEFAULT_ALEMBIC_VERSION_SCHEMA": (
        ".migrations",
        "DEFAULT_ALEMBIC_VERSION_SCHEMA",
    ),
    "DEFAULT_ALEMBIC_VERSION_TABLE_NAME": (
        ".migrations",
        "DEFAULT_ALEMBIC_VERSION_TABLE_NAME",
    ),
    "DEFAULT_ALEMBIC_VERSION_COLUMN_NAME": (
        ".migrations",
        "DEFAULT_ALEMBIC_VERSION_COLUMN_NAME",
    ),
    "platform_managed_registration_request_from_sqlalchemy_model": (
        ".models.sqlalchemy_contracts",
        "platform_managed_registration_request_from_sqlalchemy_model",
    ),
    "platform_managed_migration_registration_context": (
        ".models.sqlalchemy_contracts",
        "platform_managed_migration_registration_context",
    ),
    "register_external_sqlalchemy_model": (
        ".models.sqlalchemy_contracts",
        "register_external_sqlalchemy_model",
    ),
    "resolve_metatable_identifier": (
        ".models.sqlalchemy_contracts",
        "resolve_metatable_identifier",
    ),
    "alembic_config_for_provider": (".migrations", "alembic_config_for_provider"),
    "apply_mainsequence_migration_role": (
        ".migrations",
        "apply_mainsequence_migration_role",
    ),
    "load_alembic_metatable_migration_provider": (
        ".migrations",
        "load_alembic_metatable_migration_provider",
    ),
    "PreparedAlembicMetaTableMigration": (
        ".migrations",
        "PreparedAlembicMetaTableMigration",
    ),
    "resolve_alembic_revision_metadata": (
        ".migrations",
        "resolve_alembic_revision_metadata",
    ),
    "schema_check_constraint_name": (".models.schema_names", "schema_check_constraint_name"),
    "schema_foreign_key_name": (".models.schema_names", "schema_foreign_key_name"),
    "schema_index_name": (".models.schema_names", "schema_index_name"),
    "schema_primary_key_name": (".models.schema_names", "schema_primary_key_name"),
    "schema_table_name": (".models.schema_names", "schema_table_name"),
    "schema_unique_constraint_name": (".models.schema_names", "schema_unique_constraint_name"),
    "slugify_identifier": (".models.hashing", "slugify_identifier"),
    "sqlalchemy_naming_convention": (".models.schema_names", "sqlalchemy_naming_convention"),
    "table_contract_from_sqlalchemy_model": (
        ".models.sqlalchemy_contracts",
        "table_contract_from_sqlalchemy_model",
    ),
    "time_indexed_registration_request_from_sqlalchemy_model": (
        ".models.sqlalchemy_contracts",
        "time_indexed_registration_request_from_sqlalchemy_model",
    ),
}

_CLIENT_EXPORTS = {
    "AlembicManagementRequest": ".models.payloads",
    "BaseColumnMetaData": ".models.time_index",
    "BaseUpdateStatistics": ".models.statistics",
    "ColumnMetaData": ".models.time_index",
    "TimeIndexTableUpdate": ".models.updates",
    "TimeIndexTableUpdateDetails": ".models.updates",
    "DataSource": ".models.data_source",
    "LastUpdateIndexTimePayload": ".models.statistics",
    "LastUpdateMultiIndexStatsPayload": ".models.statistics",
    "TableUpdateRun": ".models.updates",
    "ManagedMetaTableFinalizeRequest": ".models.payloads",
    "ManagedMetaTableFinalizeResponse": ".models.payloads",
    "ManagedMetaTableFinalizeTableResult": ".models.payloads",
    "ManagedMetaTableCollectionCreateRow": ".models.payloads",
    "ManagedTimeIndexMetaTableCollectionCreateRow": ".models.payloads",
    "MetaTable": ".models.meta_table",
    "MetaTableCascadeDeleteRequest": ".models.impact",
    "MetaTableCascadeDeleteResponse": ".models.impact",
    "MetaTableCascadeDeletedTimeIndexMetaTable": ".models.impact",
    "MetaTableCascadeDeletedMetaTable": ".models.impact",
    "MetaTableImpact": ".models.impact",
    "MetaTableImpactBlocker": ".models.impact",
    "MetaTableImpactEdge": ".models.impact",
    "MetaTableImpactNode": ".models.impact",
    "MetaTableMigrationConnection": ".models.payloads",
    "MetaTableMigrationConnectionRequest": ".models.payloads",
    "ColumnEncryption": ".models.payloads",
    "MetaTableColumnContract": ".models.payloads",
    "MetaTableColumnPayload": ".models.payloads",
    "Namespace": ".models.namespace",
    "MetaTableCompiledSQLOperation": ".models.payloads",
    "MetaTableCompiledSQLDialect": ".models.payloads",
    "MetaTableCompiledSQLParamstyle": ".models.payloads",
    "MetaTableCompiledSQLTransaction": ".models.payloads",
    "MetaTableCompiledSQLVersion": ".models.payloads",
    "MetaTableContract": ".models.payloads",
    "MetaTableForeignKeyPayload": ".models.payloads",
    "MetaTableIndexPayload": ".models.payloads",
    "MetaTableManagementMode": ".models.payloads",
    "MetaTableSchemaManagementMode": ".models.payloads",
    "MetaTableOperation": ".models.payloads",
    "MetaTableOperationLimits": ".models.payloads",
    "MetaTablePhysicalContract": ".models.payloads",
    "MetaTableRequestFields": ".models.payloads",
    "MetaTableRegistrationRequest": ".models.payloads",
    "SchemaManagementRequest": ".models.payloads",
    "MetaTableStatementPayload": ".models.payloads",
    "MetaTableTransactionGuardError": ".models.base",
    "MetaTableTransactionStatement": ".models.payloads",
    "MetaTableValidateContractRequest": ".models.payloads",
    "MetaTableWriteOperation": ".models.payloads",
    "PodDataSource": ".models.data_source",
    "SessionDataSource": ".models.data_source",
    "COMPILED_SQL_V1": ".models.payloads",
    "TableUpdateNode": ".models.updates",
    "TimeIndexMetaTable": ".models.time_index",
    "TimeIndexedProfile": ".models.time_index",
    "TimeIndexedProfileBase": ".models.time_index",
    "TimeIndexedProfileDoesNotExist": ".models.base",
    "TimeIndexMetaTableRegistrationRequest": ".models.time_index",
    "UpdateBatchResponse": ".models.updates",
    "UpdateStatistics": ".models.statistics",
    "build_last_update_index_time_payload": ".models.statistics",
    "combine_index_min_max_stats": ".models.statistics",
    "get_index_progress_chunk_stats": ".models.statistics",
    "get_session_data_source": ".models.data_source",
    "request_to_datetime": ".models.statistics",
}

__all__ = ["TracerInstrumentator", *_LAZY_IMPORTS.keys(), *_CLIENT_EXPORTS]


def __getattr__(name: str):
    if name == "TracerInstrumentator":
        value = getattr(import_module("mainsequence.instrumentation"), name)
        globals()[name] = value
        return value
    if name in _LAZY_IMPORTS:
        module_name, attr_name = _LAZY_IMPORTS[name]
        module = import_module(module_name, __name__)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    if name in _CLIENT_EXPORTS:
        from metatables.contracts.sdk import require_sdk_capabilities
        require_sdk_capabilities()
        value = getattr(import_module(_CLIENT_EXPORTS[name], __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
