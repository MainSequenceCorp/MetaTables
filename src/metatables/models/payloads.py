"""Request and response records for table contracts, registration, compiled SQL and finalization."""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from mainsequence.client.base import BasePydanticModel
from mainsequence.client.exceptions import raise_for_response
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from metatables.client.endpoint import api_endpoint_scope, pin_api_endpoint
from metatables.models import base
from metatables.models.base import _MetaTablesBaseObjectOrm
from metatables.models.dtype_codec import (
    DATE,
    TIMESTAMP_TZ,
    normalize_column_dtypes_map,
    normalize_dtype_token,
    serialize_remote_parameters,
)

logger = logging.getLogger(__name__)

_TIME_INDEXED_CADENCE_RE = re.compile(
    r"^[1-9][0-9]*(mo|s|m|h|d|w|q|y)$",
    re.IGNORECASE,
)


def _normalize_time_indexed_cadence(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if not _TIME_INDEXED_CADENCE_RE.fullmatch(normalized):
        raise ValueError(
            "cadence must be an interval token such as 1m, 5m, 1h, 1d, 1w, 1mo, 1q, or 1y."
        )
    return normalized


def _storage_physical_table_name(storage: Any) -> str:
    table_name = getattr(storage, "physical_table_name", None)
    if table_name not in (None, ""):
        return str(table_name)
    raise ValueError("MetaTable local storage operations require physical_table_name.")


def _storage_time_indexed_contract(storage: Any) -> tuple[str, list[str], dict[str, Any]]:
    if hasattr(storage, "_require_time_indexed_table_contract"):
        return storage._require_time_indexed_table_contract()

    def _field(obj: Any, name: str, default: Any = None) -> Any:
        if isinstance(obj, Mapping):
            return obj.get(name, default)
        return getattr(obj, name, default)

    profile = _field(storage, "time_indexed_profile")
    if profile is None:
        raise ValueError(
            "TimeIndexMetaTable contract is incomplete: expected registered "
            "storage profile with time_index_name and index_names, got no "
            "time_indexed_profile."
        )

    time_index_name = _field(profile, "time_index_name")
    index_names = _field(profile, "index_names")
    column_dtypes_map = _field(profile, "column_dtypes_map")
    if time_index_name and index_names and column_dtypes_map:
        return (
            str(time_index_name),
            [str(name) for name in index_names],
            dict(column_dtypes_map),
        )

    raise ValueError(
        "TimeIndexMetaTable contract is incomplete: expected time_index_name, "
        "index_names, and column_dtypes_map from registered storage profile."
    )


MetaTableManagementMode = Literal["platform_managed", "external_registered"]


MetaTableSchemaManagementMode = Literal[
    "backend_managed",
    "alembic_managed",
    "external_registered",
]


MetaTableOperation = Literal["select", "insert", "update", "delete", "upsert"]


MetaTableWriteOperation = Literal["insert", "update", "delete", "upsert"]


StorageAccessMode = Literal["read_write", "read_only", "disabled"]


COMPILED_SQL_V1 = "compiled-sql.v1"


MetaTableCompiledSQLVersion = Literal["compiled-sql.v1"]


MetaTableCompiledSQLDialect = Literal["postgresql", "sqlite", "mysql", "mssql"]


# SQLite and SQL Server bind by position (qmark); PostgreSQL and MySQL by name (pyformat).
MetaTableCompiledSQLParamstyle = Literal["pyformat", "qmark"]


def _normalize_backend_type(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value)
    if not raw.strip():
        return None
    token = normalize_dtype_token(raw, remote=True)
    if token == TIMESTAMP_TZ:
        return "TIMESTAMP WITH TIME ZONE"
    if token == DATE:
        return "DATE"
    return raw


def _normalize_contract_mapping(contract: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(contract)
    columns = normalized.get("columns")
    if isinstance(columns, list):
        normalized_columns = []
        for column in columns:
            if not isinstance(column, Mapping):
                normalized_columns.append(column)
                continue
            column_dict = dict(column)
            if "data_type" in column_dict:
                column_dict["data_type"] = normalize_dtype_token(
                    column_dict["data_type"],
                    remote=True,
                )
            if "backend_type" in column_dict:
                column_dict["backend_type"] = _normalize_backend_type(
                    column_dict.get("backend_type")
                )
            normalized_columns.append(column_dict)
        normalized["columns"] = normalized_columns
    return normalized


def _contract_physical_mapping(contract: Any) -> Any:
    if isinstance(contract, Mapping):
        return contract.get("physical")
    return getattr(contract, "physical", None)


def _contract_physical_schema(contract: Any) -> str | None:
    physical = _contract_physical_mapping(contract)
    if isinstance(physical, Mapping):
        value = physical.get("schema") or physical.get("schema_") or physical.get("physical_schema")
    else:
        value = getattr(physical, "schema_", None) or getattr(
            physical,
            "physical_schema",
            None,
        )
    if value in (None, ""):
        return None
    return str(value)


def _set_contract_physical_schema(contract: Any, schema: str) -> Any:
    if isinstance(contract, Mapping):
        normalized = dict(contract)
        physical = normalized.get("physical")
        physical_mapping = dict(physical) if isinstance(physical, Mapping) else {}
        physical_mapping["schema"] = schema
        normalized["physical"] = physical_mapping
        return normalized

    physical = getattr(contract, "physical", None)
    if physical is not None and hasattr(physical, "schema_"):
        physical.schema_ = schema
    return contract


def _temporal_parameter_names(parameters: dict[str, Any] | list[Any]) -> set[str]:
    if isinstance(parameters, Mapping):
        items = parameters.items()
    else:
        items = ((str(index), value) for index, value in enumerate(parameters))
    temporal_names: set[str] = set()
    for name, value in items:
        if isinstance(value, (datetime.date, datetime.datetime)):
            temporal_names.add(str(name))
    return temporal_names


class MetaTablePhysicalContract(BasePydanticModel):
    relation_kind: Literal["table", "view"] = "table"
    schema_: str | None = Field(
        default=None,
        alias="schema",
        serialization_alias="schema",
        description=(
            "Physical database schema. This is part of MetaTable physical identity "
            "together with data_source_uid and table_name."
        ),
    )
    table_name: str | None = Field(
        default=None,
        description=(
            "Physical database table name. Required for external_registered tables; "
            "omitted by platform_managed client requests because the backend owns it."
        ),
    )

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


class ColumnEncryption(BaseModel):
    """The column is encrypted in the application process (ADR 0025)."""

    model_config = ConfigDict(extra="forbid")

    secret: str = Field(..., min_length=1, max_length=255,
                        description="Name of the Environment Secret holding the application's keyring.")


class MetaTableColumnContract(BasePydanticModel):
    name: str = Field(..., description="Physical column name in the MetaTable.")
    data_type: str = Field(..., description="Portable logical column type.")
    backend_type: str | None = Field(
        default=None,
        description=(
            "Optional backend-specific type hint. Logical UUID columns are emitted "
            "as UUID for platform-managed PostgreSQL tables."
        ),
    )
    nullable: bool = Field(
        default=True,
        description="Whether the column allows database NULL values.",
    )
    primary_key: bool = Field(
        default=False,
        description="Whether the column participates in the physical primary key.",
    )
    unique: bool = Field(
        default=False,
        description="Whether the column has a single-column unique constraint.",
    )
    server_default: str | None = Field(
        default=None,
        description=(
            "Portable database default expression for server-generated values. "
            "For platform-managed PostgreSQL UUID primary keys this is "
            "gen_random_uuid()."
        ),
    )
    description: str | None = Field(
        default=None,
        description="Optional human-readable column description.",
    )
    label: str | None = Field(
        default=None,
        description="Optional display label for UI surfaces.",
    )
    logical_name: str | None = Field(
        default=None,
        description="Optional logical or semantic column name.",
    )
    encryption: ColumnEncryption | None = Field(
        default=None,
        description="Set when values are encrypted in the application process (ADR 0025).",
    )

    @field_validator("data_type")
    @classmethod
    def _normalize_data_type(cls, value: str) -> str:
        return normalize_dtype_token(value, remote=True)

    @field_validator("backend_type")
    @classmethod
    def _normalize_backend_type(cls, value: str | None) -> str | None:
        return _normalize_backend_type(value)


class MetaTableContract(BasePydanticModel):
    version: str = "relational-table.v1"
    physical: MetaTablePhysicalContract
    columns: list[MetaTableColumnContract] = Field(default_factory=list)
    constraints: list[dict[str, Any]] = Field(default_factory=list)
    authoring: dict[str, Any] | None = None


class MetaTableColumnPayload(BasePydanticModel):
    name: str = Field(..., description="Physical column name in the MetaTable.")
    logical_name: str | None = Field(
        default=None,
        description="Optional logical or semantic column name.",
    )
    data_type: str = Field(..., description="Portable logical column type.")
    backend_type: str | None = Field(
        default=None,
        description="Optional backend-specific type hint.",
    )
    nullable: bool = Field(
        default=True,
        description="Whether the column allows database NULL values.",
    )
    primary_key: bool = Field(
        default=False,
        description="Whether the column participates in the physical primary key.",
    )
    unique: bool = Field(
        default=False,
        description="Whether the column has a single-column unique constraint.",
    )
    server_default: str | None = Field(
        default=None,
        description=(
            "Portable database default expression for server-generated values. "
            "For platform-managed PostgreSQL UUID primary keys this is "
            "gen_random_uuid()."
        ),
    )
    ordinal_position: int = Field(
        default=0,
        description="Zero-based column position from the normalized contract.",
    )
    description: str | None = Field(
        default=None,
        description="Optional human-readable column description.",
    )
    encryption: ColumnEncryption | None = Field(
        default=None,
        description="Set when values are encrypted in the application process (ADR 0025).",
    )
    label: str | None = Field(
        default=None,
        description="Optional display label for UI surfaces.",
    )
    contract_fragment: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw normalized contract fragment for this projected column.",
    )

    @field_validator("data_type")
    @classmethod
    def _normalize_data_type(cls, value: str) -> str:
        return normalize_dtype_token(value, remote=True)

    @field_validator("backend_type")
    @classmethod
    def _normalize_backend_type(cls, value: str | None) -> str | None:
        return _normalize_backend_type(value)


class MetaTableIndexPayload(BasePydanticModel):
    name: str | None = Field(None, description="Physical or database-assigned index name.")
    columns: list[str] = Field(
        default_factory=list,
        description="Physical column names included in this index.",
    )
    unique: bool = Field(default=False, description="Whether this index is unique.")
    method: str | None = Field(None, description="Backend index method, when known.")
    expression: str | None = Field(
        None,
        description="Backend index expression, when this is an expression index.",
    )
    contract_fragment: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw normalized contract fragment for this projected index.",
    )


class MetaTableForeignKeyPayload(BasePydanticModel):
    name: str | None = Field(None, description="Physical or database-assigned FK name.")
    source_columns: list[str] = Field(
        default_factory=list,
        description="Source MetaTable physical column names.",
    )
    target_table_uid: str | None = Field(
        None,
        description="Public UID of the target MetaTable.",
    )
    target_table_physical_table_name: str | None = Field(
        None,
        description="Physical table name of the target MetaTable.",
    )
    target_table_physical_schema: str | None = Field(
        None,
        description="Physical schema of the target MetaTable.",
    )
    target_columns: list[str] = Field(
        default_factory=list,
        description="Target MetaTable physical column names.",
    )
    on_delete: str | None = Field(None, description="Foreign-key delete action.")
    contract_fragment: dict[str, Any] = Field(
        default_factory=dict,
        description="Raw normalized contract fragment for this projected foreign key.",
    )

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("target_table_storage_hash", None)
            return data
        return value


class MetaTableStatementPayload(BasePydanticModel):
    sql: str = Field(..., min_length=1)
    parameters: dict[str, Any] | list[Any] = Field(default_factory=dict)
    parameter_types: dict[str, str] | None = None
    # Result columns, by the name the database returns them under, that the API renders
    # by type: "uuid" returns dashed text on every engine, as PostgreSQL does (ADR 0027).
    result_types: dict[str, Literal["uuid"]] | None = None
    paramstyle: MetaTableCompiledSQLParamstyle = "pyformat"

    @model_validator(mode="after")
    def _normalize_parameters(self) -> MetaTableStatementPayload:
        temporal_names = _temporal_parameter_names(self.parameters)
        if temporal_names:
            missing_types = temporal_names - set(self.parameter_types or {})
            if missing_types:
                raise ValueError(
                    "MetaTable compiled SQL temporal parameters require "
                    f"statement.parameter_types entries. Missing: {sorted(missing_types)}"
                )
        if self.parameter_types:
            self.parameter_types = normalize_column_dtypes_map(self.parameter_types, remote=True)
            self.parameters = serialize_remote_parameters(
                self.parameters,
                self.parameter_types,
            )
        return self


class MetaTableCodeRepositoryContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code_repository_branch_uid: str = Field(..., min_length=1)


DEFAULT_META_TABLE_OPERATION_MAX_ROWS = 1_000


DEFAULT_META_TABLE_OPERATION_STATEMENT_TIMEOUT_MS = 15_000


class MetaTableOperationLimits(BasePydanticModel):
    max_rows: int = Field(default=DEFAULT_META_TABLE_OPERATION_MAX_ROWS, ge=1)
    offset: int = Field(default=0, ge=0)
    statement_timeout_ms: int = Field(
        default=DEFAULT_META_TABLE_OPERATION_STATEMENT_TIMEOUT_MS,
        ge=1,
    )


class MetaTableCompiledSQLOperation(BasePydanticModel):
    operation: MetaTableOperation
    version: MetaTableCompiledSQLVersion = COMPILED_SQL_V1
    dialect: MetaTableCompiledSQLDialect = "postgresql"
    statement: MetaTableStatementPayload
    data_source_uid: str = Field(min_length=1)
    limits: MetaTableOperationLimits = Field(default_factory=MetaTableOperationLimits)

    @field_validator("limits", mode="before")
    @classmethod
    def default_limits(cls, value):
        return {} if value is None else value


# The API refuses longer lists (ADR 0026).
MAX_META_TABLE_TRANSACTION_STATEMENTS = 32


class MetaTableTransactionStatement(MetaTableStatementPayload):
    """One statement of a compiled transaction, with an optional row expectation.

    ``expect_rows`` is an exact count or ``"at_least_one"``. The count is the
    statement's result rows, or the rows it changed when it returns none. A miss
    rolls back the whole transaction. ``label`` names the statement in errors.
    """

    expect_rows: Annotated[int, Field(strict=True, ge=0)] | Literal["at_least_one"] | None = None
    label: str | None = Field(default=None, min_length=1, max_length=200)


class MetaTableCompiledSQLTransaction(BasePydanticModel):
    """Statements the API runs in order in one transaction it owns (ADR 0026).

    Build it with ``compile_sqlalchemy_statements`` and run it with
    ``MetaTable.execute_transaction``. Write operations only; PostgreSQL and SQLite.
    """

    operation: MetaTableWriteOperation
    version: MetaTableCompiledSQLVersion = COMPILED_SQL_V1
    dialect: MetaTableCompiledSQLDialect = "postgresql"
    statements: list[MetaTableTransactionStatement] = Field(
        min_length=1, max_length=MAX_META_TABLE_TRANSACTION_STATEMENTS
    )
    data_source_uid: str = Field(min_length=1)
    limits: MetaTableOperationLimits = Field(default_factory=MetaTableOperationLimits)

    @field_validator("limits", mode="before")
    @classmethod
    def default_limits(cls, value):
        return {} if value is None else value


class MetaTableRequestFields(BasePydanticModel):
    data_source_uid: str = Field(
        ...,
        description="Public UID of the DataSource that owns this MetaTable.",
    )
    physical_schema: str | None = Field(
        None,
        description=(
            "Physical database schema. This is part of the MetaTable physical "
            "identity and must match table_contract.physical.schema when both "
            "are provided."
        ),
    )
    table_contract: MetaTableContract | dict[str, Any]
    identifier: str | None = Field(
        default=None,
        description=(
            "Optional logical MetaTable identifier. Non-empty values are "
            "unique per catalog. Provider reconciliation uses physical identity."
        ),
    )
    namespaces: list[str] = Field(
        default_factory=list,
        description="Every namespace the table is created in (ADR 0028).",
    )
    description: str | None = None
    protect_from_deletion: bool = False
    labels: list[str] = Field(default_factory=list)
    schema_management: SchemaManagementRequest | dict[str, Any] | None = Field(
        None,
        description=(
            "Formal schema lifecycle ownership contract. Use "
            "mode='alembic_managed' for MetaTables whose physical DDL is owned "
            "by an Alembic provider and finalized after Alembic runs."
        ),
    )

    @model_validator(mode="after")
    def _normalize_table_contract(self) -> MetaTableRequestFields:
        if isinstance(self.table_contract, Mapping):
            self.table_contract = _normalize_contract_mapping(self.table_contract)
        contract_schema = _contract_physical_schema(self.table_contract)
        if self.physical_schema not in (None, "") and contract_schema not in (None, ""):
            if str(self.physical_schema) != str(contract_schema):
                raise ValueError("physical_schema must match table_contract.physical.schema.")
        if self.physical_schema in (None, "") and contract_schema not in (None, ""):
            self.physical_schema = str(contract_schema)
        elif self.physical_schema not in (None, "") and contract_schema in (None, ""):
            self.table_contract = _set_contract_physical_schema(
                self.table_contract,
                str(self.physical_schema),
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("storage_hash", None)
            return data
        return value


class MetaTableRegistrationRequest(MetaTableRequestFields):
    model_config = ConfigDict(extra="forbid")
    management_mode: MetaTableManagementMode
    provisioning: dict[str, Any] | None = None
    introspect: bool = False

    @model_validator(mode="after")
    def _validate_lifecycle_intent(self) -> MetaTableRegistrationRequest:
        self.schema_management, self.provisioning = _normalize_registration_lifecycle(
            management_mode=self.management_mode,
            schema_management=self.schema_management,
            provisioning=self.provisioning,
        )
        return self


class MetaTableValidateContractRequest(BasePydanticModel):
    table_contract: MetaTableContract | dict[str, Any]
    management_mode: MetaTableManagementMode | None = None

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("storage_hash", None)
            return data
        return value

    @model_validator(mode="after")
    def _normalize_table_contract(self) -> MetaTableValidateContractRequest:
        if isinstance(self.table_contract, Mapping):
            self.table_contract = _normalize_contract_mapping(self.table_contract)
        return self


class AlembicManagementRequest(BasePydanticModel):
    package: str = Field(
        ...,
        min_length=1,
        description="Client package or migration stream package that owns the Alembic revisions.",
    )
    migration_namespace: str = Field(
        ...,
        min_length=1,
        description="Provider-scoped migration namespace inside the package.",
    )
    provider_key: str | None = Field(
        None,
        description=(
            "Stable provider key for this Alembic stream. When omitted, TS "
            "Manager derives package:migration_namespace."
        ),
    )
    alembic_version_meta_table_uid: str | None = Field(
        None,
        description=(
            "Optional MetaTable UID for the Alembic version table that tracks this provider stream."
        ),
    )
    revision: str | None = Field(
        None,
        description="Optional last finalized Alembic revision for this MetaTable.",
    )

    @field_validator("package", "migration_namespace")
    @classmethod
    def _require_nonempty_identity(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Alembic package and migration_namespace must be non-empty.")
        return normalized

    @field_validator(
        "provider_key",
        "alembic_version_meta_table_uid",
        "revision",
    )
    @classmethod
    def _normalize_optional_identity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class SchemaManagementRequest(BasePydanticModel):
    mode: MetaTableSchemaManagementMode = Field(
        ...,
        description=(
            "Schema lifecycle owner. Alembic-managed rows are reserved before "
            "Alembic creates tables and activated through finalize-managed."
        ),
    )
    alembic: AlembicManagementRequest | dict[str, Any] | None = Field(
        None,
        description="Alembic lifecycle metadata. Required when mode is alembic_managed.",
    )

    @model_validator(mode="after")
    def _validate_owner_metadata(self) -> SchemaManagementRequest:
        if self.mode == "alembic_managed":
            if self.alembic is None:
                raise ValueError(
                    "schema_management.alembic is required when mode is 'alembic_managed'."
                )
            if isinstance(self.alembic, Mapping):
                self.alembic = AlembicManagementRequest.model_validate(self.alembic)
            return self
        if self.alembic is not None:
            raise ValueError(
                "schema_management.alembic is only valid when mode is 'alembic_managed'."
            )
        return self


def _normalize_provisioning(
    provisioning: Mapping[str, Any] | None,
    *,
    create_table: bool,
) -> dict[str, Any]:
    normalized = dict(provisioning or {})
    requested_create_table = normalized.get("create_table", create_table)
    if not isinstance(requested_create_table, bool):
        raise ValueError("provisioning.create_table must be a boolean.")
    if requested_create_table is not create_table:
        owner = "backend" if create_table else "Alembic"
        raise ValueError(
            f"{owner}-managed schema ownership requires "
            f"provisioning.create_table={str(create_table).lower()}."
        )
    if "if_not_exists" in normalized and not isinstance(normalized["if_not_exists"], bool):
        raise ValueError("provisioning.if_not_exists must be a boolean.")
    normalized["create_table"] = create_table
    normalized.setdefault("if_not_exists", True)
    return normalized


def _normalize_registration_lifecycle(
    *,
    management_mode: MetaTableManagementMode,
    schema_management: SchemaManagementRequest | Mapping[str, Any] | None,
    provisioning: Mapping[str, Any] | None,
) -> tuple[SchemaManagementRequest, dict[str, Any] | None]:
    if schema_management is None:
        default_mode: MetaTableSchemaManagementMode = (
            "external_registered" if management_mode == "external_registered" else "backend_managed"
        )
        normalized_schema_management = SchemaManagementRequest(mode=default_mode)
    else:
        normalized_schema_management = SchemaManagementRequest.model_validate(schema_management)

    schema_mode = normalized_schema_management.mode
    if management_mode == "external_registered":
        if schema_mode != "external_registered":
            raise ValueError(
                "external_registered catalog ownership requires "
                "schema_management.mode='external_registered'."
            )
        if provisioning is not None:
            raise ValueError(
                "external_registered tables already exist and cannot include provisioning."
            )
        return normalized_schema_management, None

    if schema_mode == "external_registered":
        raise ValueError(
            "platform_managed catalog ownership cannot use "
            "schema_management.mode='external_registered'."
        )
    if schema_mode == "backend_managed":
        return normalized_schema_management, _normalize_provisioning(
            provisioning,
            create_table=True,
        )
    return normalized_schema_management, _normalize_provisioning(
        provisioning,
        create_table=False,
    )


class ManagedMetaTableCollectionCreateRow(BasePydanticModel):
    """Alembic reservation intent for the relational MetaTable collection."""

    data_source_uid: str = Field(..., min_length=1)
    identifier: str | None = None
    namespaces: list[str] = Field(default_factory=list)
    description: str | None = None
    labels: list[str] = Field(default_factory=list)
    management_mode: Literal["platform_managed"] = "platform_managed"
    provisioning_status: Literal["reserved"] = "reserved"
    is_alembic_managed: Literal[True] = True
    migration_package: str = Field(..., min_length=1)
    migration_namespace: str = Field(..., min_length=1)
    migration_provider_key: str | None = None
    alembic_version_meta_table_uid: str | None = None
    alembic_revision: str | None = None
    physical_schema: str = Field(..., min_length=1)
    physical_table_name: str = Field(..., min_length=1)
    protect_from_deletion: bool = False
    table_contract: dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def _normalize_contract_model(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        table_contract = data.get("table_contract")
        if isinstance(table_contract, BaseModel):
            data["table_contract"] = table_contract.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
            )
        return data

    @model_validator(mode="after")
    def _validate_physical_identity(self) -> ManagedMetaTableCollectionCreateRow:
        self.table_contract = _normalize_contract_mapping(self.table_contract)
        physical = self.table_contract.get("physical")
        if not isinstance(physical, Mapping):
            raise ValueError("table_contract.physical is required for managed reservation.")
        normalized_physical = dict(physical)
        contract_schema = _contract_physical_schema(self.table_contract)
        if contract_schema not in (None, self.physical_schema):
            raise ValueError("physical_schema must match table_contract.physical.schema.")
        contract_table_name = normalized_physical.get("table_name")
        if contract_table_name != self.physical_table_name:
            raise ValueError("physical_table_name must match table_contract.physical.table_name.")
        normalized_physical["schema"] = self.physical_schema
        normalized_physical.pop("schema_", None)
        self.table_contract["physical"] = normalized_physical
        return self


class ManagedTimeIndexMetaTableCollectionCreateRow(ManagedMetaTableCollectionCreateRow):
    """Alembic reservation intent for the time-indexed MetaTable collection."""

    time_index_name: str = Field(..., min_length=1)
    cadence: str | None = Field(None, max_length=32)

    @field_validator("cadence")
    @classmethod
    def _normalize_managed_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)


class MetaTableMigrationConnectionRequest(BasePydanticModel):
    purpose: Literal["schema_migration"] = "schema_migration"
    package: str = ""
    migration_namespace: str = ""
    migration_provider_key: str = ""
    ttl_seconds: int = Field(default=900, ge=60, le=3600)


class MetaTableMigrationConnection(BasePydanticModel):
    _api_endpoint: Any = PrivateAttr(default=None)
    ok: bool
    data_source_uid: str
    dialect: str
    credential_kind: str
    role_name: str | None = None
    owner_role_name: str | None = None
    expires_at: datetime.datetime | None = None
    uri: str = Field(repr=False)
    tls: dict[str, Any] = Field(default_factory=dict, repr=False)
    runtime_lease_uid: UUID | None = None
    runtime_instance_id: str | None = None

    model_config = ConfigDict(extra="allow")

    @pin_api_endpoint
    def close(self) -> None:
        """Release the developer runtime hold after all database work has ended.

        A release names one lease and the API answers it the same when it was already
        released, so a transient answer is retried (MetaTables #169).
        """
        if self.runtime_lease_uid is None:
            return

        class RuntimeMigration(_MetaTablesBaseObjectOrm):
            ENDPOINT = f"runtime-migrations/{self.runtime_lease_uid}/release/"

        with api_endpoint_scope(self._api_endpoint):
            response = base.data_request(
                s=RuntimeMigration.build_session(), loaders=RuntimeMigration.LOADERS,
                r_type="POST", url=RuntimeMigration.get_object_url(),
                payload={"headers": {"X-MetaTables-Runtime-Instance": self.runtime_instance_id},
                         "json": {}},
                retry_safe=True,
            )
        raise_for_response(response)
        self.runtime_lease_uid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # The migration's own outcome stands: its work has committed or its error is
        # the one to report. Only runtime reconfiguration reads the hold, and a hosted
        # API never reconfigures (MetaTables #169).
        try:
            self.close()
        except Exception as error:
            logger.warning(
                "Could not release migration runtime hold %s: %s. A Local API refuses "
                "runtime reconfiguration until it restarts.", self.runtime_lease_uid, error,
            )


class ManagedMetaTableFinalizeRequest(BasePydanticModel):
    authored_metadata: dict[str, dict[str, Any]] | None = Field(
        None,
        description="Current authored descriptions, labels, cadence and column metadata, keyed by requested UID.",
    )
    meta_table_uids: list[str] = Field(
        ...,
        min_length=1,
        description="Reserved Alembic-managed MetaTable UIDs to reconcile and activate.",
    )
    migration_package: str | None = Field(
        None,
        description="Alembic provider package that owns these MetaTables.",
    )
    migration_namespace: str | None = Field(
        None,
        description="Alembic provider namespace that owns these MetaTables.",
    )
    migration_provider_key: str | None = Field(
        None,
        description="Alembic provider key guard for these MetaTables, when known.",
    )
    alembic_version_meta_table_uid: str | None = Field(
        None,
        description="MetaTable UID for the Alembic version table, when known.",
    )
    alembic_revision: str | None = Field(
        None,
        description="Revision label to store after successful finalization, when known.",
    )
    removed_meta_table_uids: list[str] | None = Field(
        None,
        description=(
            "UIDs of requested MetaTables the provider removed from its models or "
            "dropped in this run. Only these lose their catalog binding when their "
            "physical table is absent; any other missing table fails finalization."
        ),
    )
    renamed_meta_tables: dict[str, dict[str, str]] | None = Field(
        None,
        description=(
            "Requested MetaTables whose tables this run's revisions renamed, keyed by UID, "
            "each with its `from_table_name` and new `table_name`. Finalization keeps the "
            "MetaTable and binds it to the new name once the new table exists and the old "
            "one does not (ADR 0037)."
        ),
    )
    renamed_columns: dict[str, dict[str, str]] | None = Field(
        None,
        description=(
            "Requested MetaTables whose columns this run's revisions renamed, keyed by UID, "
            "each mapping an old column name to its new one. The time-index profile and "
            "what the catalog holds about each column follow the rename (ADR 0039)."
        ),
    )
    time_index_profiles: dict[str, dict[str, Any]] | None = Field(
        None,
        description=(
            "The `time_index_name`, `index_names` and optional `storage_layout` the models of "
            "requested time-index MetaTables declare, keyed by UID, where the stored profile "
            "is stale. Finalization corrects the profile when the table has a unique key over "
            "the declared columns and none over the stored ones (ADR 0039)."
        ),
    )


class ManagedMetaTableFinalizeTableResult(BasePydanticModel):
    meta_table_uid: str = Field(..., description="Public UID of the finalized MetaTable.")
    identifier: str | None = Field(
        None,
        description="Catalog-wide logical MetaTable identifier, when present.",
    )
    physical_table_name: str | None = Field(
        None,
        description="Physical table name reconciled against the data source.",
    )
    physical_schema: str | None = Field(
        None,
        description="Physical schema reconciled against the data source.",
    )
    previous_provisioning_status: str = Field(
        ...,
        description="Provisioning status before the finalize-managed attempt.",
    )
    provisioning_status: str = Field(
        ...,
        description="Provisioning status after the finalize-managed attempt.",
    )
    table_kind: str = Field(..., description="Backend table kind after reconciliation.")
    time_indexed: bool = Field(..., description="Whether the MetaTable is time-indexed.")
    cadence: str | None = Field(
        None,
        max_length=32,
        description="Optional declared cadence for time-indexed MetaTables.",
    )
    finalized: bool = Field(
        ...,
        description="True when this row was reconciled and activated by this call.",
    )
    physical_table_exists: bool = Field(
        ...,
        description="Whether the backend found the physical table during reconciliation.",
    )
    deleted: bool = Field(
        default=False,
        description="Whether this MetaTable row was deleted during finalization cleanup.",
    )
    schema_management_mode: str | None = Field(
        None,
        description="Backend schema management mode implied by the managed endpoint.",
    )
    migration_package: str | None = Field(None, description="Alembic provider package.")
    migration_namespace: str | None = Field(None, description="Alembic provider namespace.")
    migration_provider_key: str | None = Field(None, description="Resolved provider key.")
    alembic_version_meta_table_uid: str | None = Field(
        None,
        description="MetaTable UID for the provider Alembic version table, when known.",
    )
    alembic_revision: str | None = Field(
        None,
        description="Last Alembic revision recorded for this MetaTable, when known.",
    )
    error: dict[str, Any] | None = Field(
        None,
        description="Per-table structured error when finalization did not activate this row.",
    )

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("storage_hash", None)
            return data
        return value


class ManagedMetaTableFinalizeResponse(BasePydanticModel):
    ok: bool = Field(
        ...,
        description="True only when every requested MetaTable is active after finalization.",
    )
    finalized_count: int = Field(..., description="Number of rows finalized by this call.")
    active_count: int = Field(..., description="Number of requested rows now active.")
    reserved_count: int = Field(..., description="Number of requested rows still reserved.")
    failed_count: int = Field(..., description="Number of requested rows with errors.")
    tables: list[ManagedMetaTableFinalizeTableResult] = Field(
        ...,
        description="Per-MetaTable finalization results.",
    )

    model_config = ConfigDict(extra="allow")


MetaTableRequestFields.model_rebuild()
MetaTableRegistrationRequest.model_rebuild()
ManagedMetaTableCollectionCreateRow.model_rebuild()
ManagedTimeIndexMetaTableCollectionCreateRow.model_rebuild()
