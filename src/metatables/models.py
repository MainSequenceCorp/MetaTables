from __future__ import annotations

import base64
import concurrent.futures
import copy
import datetime
import gzip
import ipaddress
import json
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import numpy as np
import pandas as pd
import requests
from mainsequence.client.base import (
    BaseObjectOrm,
    BasePydanticModel,
    LabelableObjectMixin,
)
from mainsequence.client.exceptions import ConflictError, raise_for_response
from mainsequence.client.utils import (
    DateInfo,
    make_request,
    serialize_to_json,
)
from mainsequence.client.value_sets import OpenValueSet
from mainsequence.logconf import logger
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from .dtype_codec import (
    DATE,
    TIMESTAMP_TZ,
    normalize_column_dtypes_map,
    normalize_dtype_token,
    pandas_dtypes_to_column_map,
    prepare_dataframe_for_remote_write,
    record_definitions_to_column_dtypes_map,
    serialize_remote_parameters,
    token_to_pandas_series,
)
from .endpoint import api_endpoint_scope, get_api_url, pin_api_endpoint, resolve_api_endpoint
from .statistics_keys import statistics_key
from .transport import api_loaders, data_request, release_session


class _MetaTablesBaseObjectOrm(BaseObjectOrm):
    """All resources share one API resolver, independent of SDK platform routes."""

    ROOT_URL: ClassVar[str | None] = None
    LOADERS: ClassVar = api_loaders
    get = classmethod(pin_api_endpoint(BaseObjectOrm.get.__func__))
    iter_filter = classmethod(pin_api_endpoint(BaseObjectOrm.iter_filter.__func__))
    create = classmethod(pin_api_endpoint(BaseObjectOrm.create.__func__))
    _patch_by_reference = classmethod(pin_api_endpoint(BaseObjectOrm._patch_by_reference.__func__))
    _destroy_by_reference = classmethod(pin_api_endpoint(BaseObjectOrm._destroy_by_reference.__func__))
    # MetaTables owns its resource routes, including named URL lookups.
    END_POINTS: ClassVar[dict[str, str]] = {
        **BaseObjectOrm.END_POINTS,
        "DataSource": "data-sources",
        "TimeIndexMetaTable": "time-index-meta-tables",
        "TimeIndexTableUpdate": "time-index-table-updates",
        "TimeIndexTableUpdateDetails": "time-index-table-update-details",
        "TableUpdateRun": "table-update-runs",
    }

    @classmethod
    def build_session(cls):
        token = os.environ.get("METATABLES_LOCAL_TOKEN")
        if token:
            target = urlsplit(cls.get_object_url())
            try:
                loopback = ipaddress.ip_address(target.hostname).is_loopback
            except ValueError:
                loopback = False
            if target.scheme == "http" and loopback:
                # Keep the local secret out of the SDK's shared platform session.
                local_session = requests.Session()
                local_session.headers["X-MetaTables-Local-Token"] = token
                return local_session
        if resolve_api_endpoint().release_uid is not None:
            return release_session()
        return super().build_session()

    @classmethod
    def get_object_url(cls, custom_endpoint_name=None):
        root_url = get_api_url()
        endpoint = getattr(cls, "ENDPOINT", None) if custom_endpoint_name is None else None
        if not endpoint:
            endpoint_name = custom_endpoint_name or cls.class_name()
            try:
                endpoint = cls.END_POINTS[endpoint_name]
            except KeyError as exc:
                raise ValueError(f"MetaTables endpoint mapping missing for {endpoint_name!r}") from exc
        return f"{root_url.rstrip('/')}/{endpoint.lstrip('/')}"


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


def _strip_client_metadata(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_client_metadata(item) for key, item in value.items() if key != "orm_class"
        }
    if isinstance(value, list):
        return [_strip_client_metadata(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_client_metadata(item) for item in value]
    return value


def _payload_json(payload: Mapping[str, Any] | BasePydanticModel) -> dict[str, Any]:
    if isinstance(payload, BasePydanticModel):
        return _strip_client_metadata(
            payload.model_dump(mode="json", by_alias=True, exclude_none=True)
        )

    def convert(value: Any) -> Any:
        if isinstance(value, BasePydanticModel):
            return _strip_client_metadata(
                value.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        if isinstance(value, Mapping):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        if isinstance(value, tuple):
            return [convert(item) for item in value]
        return value

    return _strip_client_metadata(
        serialize_to_json({key: convert(value) for key, value in dict(payload).items()})
    )


def _payload_json_sequence(
    payloads: Sequence[Mapping[str, Any] | BasePydanticModel],
) -> list[dict[str, Any]]:
    return [_payload_json(payload) for payload in payloads]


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


class RunPlanDiffersError(ConflictError):
    """The run's plan names other dependencies than the API has registered: HTTP 409
    ``run_plan_differs``. A run that skipped reading them rebuilds them (MetaTables #154).
    """

    code = "run_plan_differs"


class UpdateExecutionActiveError(ConflictError):
    """Another process is running this update: HTTP 409 ``update_execution_active``.

    ``run_uid`` is the run that holds the update's execution, or ``None`` when the
    API recorded none (MetaTables #148).
    """

    code = "update_execution_active"

    def __init__(self, message: str, *, run_uid: str | None, response: Any = None, payload: Any = None):
        super().__init__(message, response=response, payload=payload)
        self.run_uid = run_uid


class MetaTableTransactionGuardError(ConflictError):
    """A statement of ``MetaTable.execute_transaction`` missed its ``expect_rows``.

    The API rolled back every statement of the transaction. It answers HTTP 409
    with code ``compiled_sql_guard_failed``; database errors are HTTP 400
    ``BadRequestError`` instead. ``statement_index`` counts from 0.
    """

    code = "compiled_sql_guard_failed"

    def __init__(
        self,
        message: str,
        *,
        statement_index: int | None,
        label: str | None = None,
        expect_rows: int | str | None = None,
        row_count: int | None = None,
        response: Any = None,
        payload: Any = None,
    ):
        super().__init__(message, response=response, payload=payload)
        self.statement_index = statement_index
        self.label = label
        self.expect_rows = expect_rows
        self.row_count = row_count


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
        """Release the developer runtime hold after all database work has ended."""
        if self.runtime_lease_uid is None:
            return

        class RuntimeMigration(_MetaTablesBaseObjectOrm):
            ENDPOINT = f"runtime-migrations/{self.runtime_lease_uid}/release/"

        with api_endpoint_scope(self._api_endpoint):
            response = make_request(
                s=RuntimeMigration.build_session(), loaders=RuntimeMigration.LOADERS,
                r_type="POST", url=RuntimeMigration.get_object_url(),
                payload={"headers": {"X-MetaTables-Runtime-Instance": self.runtime_instance_id},
                         "json": {}},
            )
        raise_for_response(response)
        self.runtime_lease_uid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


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


class MetaTableCascadeDeleteRequest(BasePydanticModel):
    confirm_cascade_delete: Literal[True] = Field(
        ...,
        description="Explicit confirmation required for destructive cascade deletion.",
    )
    delete_referencing_meta_tables: bool = Field(
        default=True,
        description="Delete MetaTables that reference the selected MetaTable.",
    )
    delete_referencing_time_index_meta_tables: bool = Field(
        default=True,
        description="Delete TimeIndexMetaTables that reference the selected MetaTable.",
    )
    override_schema_management_protection: bool = Field(
        default=False,
        description=(
            "Explicitly allow deletion of Alembic-managed MetaTables. The backend "
            "requires an edit grant on every affected table; table protection remains enforced."
        ),
    )

    @field_validator("confirm_cascade_delete", mode="before")
    @classmethod
    def _require_explicit_confirmation(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("confirm_cascade_delete must be explicitly set to true.")
        return value


class MetaTableCascadeDeletedMetaTable(BasePydanticModel):
    meta_table_uid: str
    physical_schema: str | None = None
    physical_table_name: str | None = None
    management_mode: OpenValueSet[MetaTableManagementMode]
    physical_table_drop_scheduled: bool
    physical_table_drop_cascade: bool
    schema_management_protection_overridden: bool


class MetaTableCascadeDeletedTimeIndexMetaTable(BasePydanticModel):
    type: Literal["meta_table"]
    table_kind: Literal["time_indexed"]
    time_indexed: Literal[True]
    uid: str
    identifier: str | None = None
    namespaces: list[str] = Field(default_factory=list)
    physical_schema: str | None = None
    physical_table_name: str | None = None


class MetaTableCascadeDeleteResponse(BasePydanticModel):
    ok: Literal[True]
    action: Literal["delete_with_cascade"]
    root_meta_table_uid: str
    deleted_meta_tables: list[MetaTableCascadeDeletedMetaTable]
    deleted_time_index_meta_tables: list[MetaTableCascadeDeletedTimeIndexMetaTable]
    deleted_meta_table_count: int = Field(..., ge=0)
    deleted_time_index_meta_table_count: int = Field(..., ge=0)
    blocking_edges: list[dict[str, Any]]


MetaTableImpactAction = Literal["delete_rows", "update_keys", "drop_table"]


class MetaTableImpactNode(BasePydanticModel):
    """A table, unregistered relation, update or opaque hidden table in an impact graph."""

    id: str
    type: OpenValueSet[Literal["meta_table", "relation", "update", "hidden"]]
    uid: str | None = None
    identifier: str | None = None
    namespaces: list[str] = Field(default_factory=list)
    table_kind: str | None = None
    physical_schema: str | None = None
    physical_table_name: str | None = None
    output_table_uid: str | None = None
    effects: list[str] = Field(
        default_factory=list,
        description="What the action does here: drop, delete, update or input_changed.",
    )
    can_write: bool | None = Field(
        default=None,
        description="Whether the caller may write this table; None for updates.",
    )


class MetaTableImpactEdge(BasePydanticModel):
    """Points from the dependent (referencing table or reading update) to what it depends on."""

    source: str
    target: str
    kind: OpenValueSet[Literal["foreign_key", "alembic_version", "reads"]]
    effect: str = Field(
        ...,
        description=(
            "cascade_delete, cascade_update, set_null, set_default, restrict "
            "(fails while referencing rows exist), drop or reads."
        ),
    )
    name: str | None = None
    on_delete: str | None = None
    on_update: str | None = None


class MetaTableImpactBlocker(BasePydanticModel):
    code: str
    message: str
    node: str | None = None


class MetaTableImpact(BasePydanticModel):
    """The API's answer to what an action reaches and whether the caller may run it."""

    root_uid: str
    action: MetaTableImpactAction
    allowed: bool
    nodes: list[MetaTableImpactNode]
    edges: list[MetaTableImpactEdge]
    blockers: list[MetaTableImpactBlocker]


class DataSource(BasePydanticModel, _MetaTablesBaseObjectOrm):
    """API-owned effective storage descriptor with MetaTables operations."""
    uid: str
    data_source_uid: str | None = None
    display_name: str | None = None
    class_type: str | None = None
    status: str | None = None
    storage_access_mode: str | None = None

    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {"search": ["exact"]}
    configuration: dict | None = Field(default=None, repr=False)
    is_default: bool = False
    can_manage: bool = False
    created_at: datetime.datetime | None = None
    extra_arguments: dict | None = Field(default=None, repr=False, exclude=True)

    @classmethod
    def register(cls, *, display_name: str, class_type: str, configuration: dict,
                 storage_access_mode: str = "read_write", is_default: bool = False):
        return cls.create(display_name=display_name, class_type=class_type, configuration=configuration,
                          storage_access_mode=storage_access_mode, is_default=is_default)

    @pin_api_endpoint
    def configure(self, **changes):
        response = make_request(s=self.build_session(), loaders=self.LOADERS, r_type="PATCH",
            url=f"{self.get_object_url()}/{self.uid}/", payload={"json": changes})
        raise_for_response(response)
        return type(self)(**response.json())

    @pin_api_endpoint
    def check_connection(self):
        response = make_request(s=self.build_session(), loaders=self.LOADERS, r_type="POST",
            url=f"{self.get_object_url()}/{self.uid}/validate/", payload={"json": {}})
        raise_for_response(response)
        return type(self)(**response.json())

    STATUS_AVAILABLE: ClassVar[str] = "AVAILABLE"
    STORAGE_ACCESS_MODE_READ_WRITE: ClassVar[str] = "read_write"
    STORAGE_ACCESS_MODE_READ_ONLY: ClassVar[str] = "read_only"
    STORAGE_ACCESS_MODE_DISABLED: ClassVar[str] = "disabled"

    @property
    def allows_runtime_reads(self) -> bool:
        return self.storage_access_mode in {"read_write", "read_only"}

    @property
    def allows_runtime_writes(self) -> bool:
        return self.storage_access_mode == "read_write"



    def insert_data_into_table(
        self,
        serialized_data_frame: pd.DataFrame,
        table_update: Any,
        overwrite: bool,
        time_index_name: str,
        index_names: list,
        grouped_dates: dict,
        column_dtypes_map: Mapping[str, Any] | None = None,
        update_statistics: str | None = None,
        on_statistics: Callable[[dict], Any] | None = None,
    ):
        TimeIndexTableUpdate.post_data_frame_in_chunks(
            serialized_data_frame=serialized_data_frame,
            table_update=table_update,
            data_source=self,
            index_names=index_names,
            time_index_name=time_index_name,
            overwrite=overwrite,
            column_dtypes_map=column_dtypes_map,
            update_statistics=update_statistics,
            on_statistics=on_statistics,
        )


    def get_data_by_time_index(
        self,
        table_update: Any,
        start_date: datetime.datetime | None = None,
        end_date: datetime.datetime | None = None,
        great_or_equal: bool = True,
        less_or_equal: bool = True,
        columns: list[str] | None = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ) -> pd.DataFrame:
        df = table_update.get_data_between_dates_from_api(
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
            columns=columns, page_size=page_size, max_rows=max_rows,
            max_bytes=max_bytes, deadline_seconds=deadline_seconds,
        )
        if len(df) == 0:
            logger.warning(f"No data returned from remote API for {table_update.update_hash}")
            return df

        time_index_name, index_names, column_dtypes_map = _storage_time_indexed_contract(
            table_update.output_table
        )
        try:
            df[time_index_name] = token_to_pandas_series(
                df[time_index_name],
                TIMESTAMP_TZ,
                is_time_index=True,
            )
        except Exception as e:
            raise e
        columns_to_loop = set(columns or column_dtypes_map.keys()) | set(index_names)
        for c, c_type in column_dtypes_map.items():
            if c not in columns_to_loop:
                continue
            if c in df.columns:
                df[c] = token_to_pandas_series(
                    df[c],
                    c_type,
                    is_time_index=c == time_index_name,
                )
        df = df.set_index(index_names)
        return df


Role = Literal["metadata_viewer", "data_viewer", "data_writer", "editor", "owner"]


class MetaTableNamespaceRef(BasePydanticModel):
    """One namespace a table is in (ADR 0028).

    ``source`` is ``declared`` when the application's code put the table there, and its
    migration keeps it so, or ``manual`` when a person added it.
    """

    uid: str
    name: str
    source: OpenValueSet[Literal["declared", "manual"]] = "declared"


class _AccessRoles:
    """Roles on a namespace or table (ADR 0024): read, grant, revoke and explain."""

    @pin_api_endpoint
    def get_access(self, *, timeout=None) -> dict[str, Any]:
        """Bindings on this object, inherited ones, your own role and the access revision.

        Needs ``get_access`` on the object (``editor`` or ``owner``)."""
        return self._access_request("GET", "access/", timeout=timeout)

    @pin_api_endpoint
    def grant_role(self, principal_uid: str, role: Role, *,
                   principal_kind: Literal["user", "team", "branch"] = "user",
                   timeout=None) -> dict[str, Any]:
        """Grant ``role`` to a User, Team or code repository branch, replacing its current
        binding on this object. A branch (ADR 0029) is named by its branch UID: every workload
        declared on it gets the role, and it is never granted ``owner``."""
        uid = str(UUID(str(principal_uid)))
        current = self._access_request("GET", "access/me/", timeout=timeout)
        return self._access_request("POST", "access/changes/", body={
            "revision": current["revision"],
            "grant": [{"principal_kind": principal_kind, "principal_uid": uid, "role": role}]}, timeout=timeout)

    @pin_api_endpoint
    def revoke_role(self, principal_uid: str, *, principal_kind: Literal["user", "team", "branch"] = "user",
                    timeout=None) -> dict[str, Any]:
        """Remove a User's, Team's or branch's binding; access through other bindings remains."""
        uid = str(UUID(str(principal_uid)))
        current = self._access_request("GET", "access/me/", timeout=timeout)
        return self._access_request("POST", "access/changes/", body={
            "revision": current["revision"],
            "revoke": [{"principal_kind": principal_kind, "principal_uid": uid}]}, timeout=timeout)

    @pin_api_endpoint
    def allowed_actions(self, *, timeout=None) -> list[str]:
        """The actions you hold on this object."""
        return self._access_request("GET", "access/me/", timeout=timeout)["allowed_actions"]

    @pin_api_endpoint
    def explain(self, action: str, *, user_uid: str | None = None, timeout=None) -> dict[str, Any]:
        """Why you, or another User, can or cannot do ``action`` on this object."""
        params = {"action": action, **({"user_uid": str(UUID(str(user_uid)))} if user_uid else {})}
        return self._access_request("GET", "access/explain/", params=params, timeout=timeout)

    def _access_request(self, method, action, *, body=None, params=None, timeout=None):
        payload = {"json": body} if body is not None else {"params": params or {}}
        response = make_request(s=type(self).build_session(), loaders=type(self).LOADERS, r_type=method,
            url=f"{self._access_base_url()}/{self._public_uid()}/{action}", payload=payload, time_out=timeout)
        raise_for_response(response, payload=payload)
        return response.json()


class Namespace(_AccessRoles, BasePydanticModel, _MetaTablesBaseObjectOrm):
    """A group of tables whose roles apply to every table in it (ADR 0024)."""
    uid: str
    name: str
    description: str | None = None
    created_at: datetime.datetime | None = None
    relational_table_count: int = 0
    time_index_table_count: int = 0

    ROOT_URL: ClassVar[str | None] = None
    ENDPOINT: ClassVar[str] = "namespaces"
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {"search": ["exact"]}

    @classmethod
    @pin_api_endpoint
    def create(cls, name: str, *, description: str | None = None, timeout=None) -> "Namespace":
        """Create a namespace whose name is free; you become its owner."""
        payload = {"json": {"name": name, **({"description": description} if description else {})}}
        response = make_request(s=cls.build_session(), loaders=cls.LOADERS, r_type="POST",
                                url=f"{cls.get_object_url().rstrip('/')}/", payload=payload, time_out=timeout)
        raise_for_response(response, payload=payload)
        return cls(**response.json())

    @classmethod
    @pin_api_endpoint
    def declare_branch_access(cls, roles: Mapping[str, str], *, timeout=None) -> dict[str, Any]:
        """Declare the roles of every workload on the caller's own branch (ADR 0029).

        ``roles`` maps namespace names to roles below ``owner``. It replaces the branch's
        previous declaration. A caller that is not a workload with a branch changes nothing
        and gets ``applied: False``. Migration providers call this through ``branch_access``.
        """
        payload = {"json": {"roles": dict(roles)}}
        response = make_request(s=cls.build_session(), loaders=cls.LOADERS, r_type="POST",
                                url=f"{cls.get_object_url().rstrip('/')}/branch-access/", payload=payload,
                                time_out=timeout)
        raise_for_response(response, payload=payload)
        return response.json()

    def _public_uid(self) -> str:
        return str(UUID(str(self.uid)))

    @classmethod
    def _access_base_url(cls) -> str:
        return cls.get_object_url().rstrip("/")


class MetaTable(
    _AccessRoles, BasePydanticModel, LabelableObjectMixin, _MetaTablesBaseObjectOrm,
):
    _request_detail_action = pin_api_endpoint(LabelableObjectMixin._request_detail_action)

    @classmethod
    def _access_base_url(cls) -> str:
        return MetaTable.get_object_url().rstrip("/")

    ROOT_URL: ClassVar[str | None] = None
    ENDPOINT: ClassVar[str] = "meta-tables"
    COLLECTION_CREATE_ROW_MODEL: ClassVar[type[ManagedMetaTableCollectionCreateRow]] = (
        ManagedMetaTableCollectionCreateRow
    )
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "identifier": ["in", "exact", "contains"],
        "uid": ["in", "exact"],
        "data_source__uid": ["in", "exact"],
        "namespace": ["exact", "contains", "in", "isnull"],
        "management_mode": ["exact", "in"],
        "provisioning_status": ["exact", "in"],
        "schema_management_mode": ["exact", "in"],
        "migration_provider_key": ["exact", "in"],
        "physical_schema": ["exact", "in"],
        "physical_table_name": ["exact", "contains", "in"],
        "labels": ["exact", "in", "contains"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "str",
        "uid__in": "str",
        "data_source__uid": "uid",
        "data_source__uid__in": "uid",
        "physical_schema": "str",
        "physical_schema__in": "str",
        "labels": "str",
        "labels__in": "str",
        "labels__contains": "str",
    }
    DESTROY_QUERY_PARAMS: ClassVar[dict[str, str]] = {
        "full_delete_selected": "bool",
        "full_delete_downstream_tables": "bool",
        "delete_with_no_table": "bool",
        "override_protection": "bool",
    }
    DESTROY_QUERY_PARAM_DESCRIPTIONS: ClassVar[dict[str, str]] = {
        "full_delete_selected": "Fully delete the selected table metadata row.",
        "full_delete_downstream_tables": (
            "Delete downstream table metadata dependencies starting from the selected row."
        ),
        "delete_with_no_table": (
            "Scan table metadata rows and fully delete records whose backing database table "
            "does not exist."
        ),
        "override_protection": (
            "Compatibility flag; ordinary deletion does not bypass table protection."
        ),
    }

    uid: str | None = Field(None, description="Public uid of this MetaTable.")
    data_source: DataSource | None = None
    data_source_uid: str | None = None
    identifier: str | None = Field(
        default=None,
        description=(
            "Optional logical MetaTable identifier. Non-empty values are "
            "unique per catalog. Provider reconciliation uses physical identity."
        ),
    )
    namespaces: list[MetaTableNamespaceRef] = Field(
        default_factory=list,
        description="Every namespace the table is in, each with who put it there (ADR 0028).",
    )
    description: str | None = None
    labels: list[str] = Field(default_factory=list)
    management_mode: OpenValueSet[MetaTableManagementMode]
    provisioning_status: OpenValueSet[Literal["reserved", "active"]] = "active"
    schema_management_mode: OpenValueSet[MetaTableSchemaManagementMode] = "backend_managed"
    schema_management: dict[str, Any] = Field(default_factory=dict)
    migration_package: str | None = None
    migration_namespace: str | None = None
    migration_provider_key: str | None = None
    alembic_version_meta_table_uid: str | None = None
    alembic_revision: str | None = None
    physical_schema: str | None = None
    physical_table_name: str
    table_contract: dict[str, Any] = Field(default_factory=dict)
    contract_version: str = "relational-table.v1"
    table_kind: str | None = None
    time_indexed: bool | None = None
    introspection_snapshot: dict[str, Any] = Field(default_factory=dict)
    protect_from_deletion: bool = False
    columns: list[MetaTableColumnPayload] = Field(default_factory=list)
    indexes_meta: list[MetaTableIndexPayload] = Field(default_factory=list)
    foreign_keys: list[MetaTableForeignKeyPayload] = Field(default_factory=list)
    incoming_fks: list[MetaTableForeignKeyPayload] = Field(default_factory=list)
    creation_date: datetime.datetime | None = None
    created_by_user_uid: str | None = None
    registration: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)

    @classmethod
    def _sdk_owned_create_context(cls, operation: str) -> dict[str, str]:
        # MetaTable collection creation has its own managed code_repository_context contract.
        return {}

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_storage_hash(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            data = dict(value)
            data.pop("storage_hash", None)
            return data
        return value

    def _public_uid(self) -> str:
        if self.uid in (None, ""):
            raise ValueError("MetaTable must have a uid before calling this endpoint.")
        return str(self.uid)

    @pin_api_endpoint
    def issue_migration_connection(
        self,
        request: MetaTableMigrationConnectionRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> MetaTableMigrationConnection:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableMigrationConnectionRequest(**kwargs)
        if isinstance(payload, Mapping):
            payload = MetaTableMigrationConnectionRequest(**payload)
        payload = _with_current_metatable_code_repository_context(payload)
        response = self._post_detail_action(
            "migration-connection",
            payload,
            timeout=timeout,
        )
        connection = MetaTableMigrationConnection(**response)
        connection._api_endpoint = resolve_api_endpoint()
        return connection

    @classmethod
    def _deserialize_search_response(cls, data: Any):
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            hydrated = dict(data)
            hydrated["results"] = [cls(**item) for item in hydrated["results"]]
            return hydrated

        if isinstance(data, list):
            return [cls(**item) for item in data]

        if isinstance(data, dict):
            return cls(**data)

        return data

    @classmethod
    @pin_api_endpoint
    def _post_action(
        cls,
        action_name: str,
        payload: Mapping[str, Any] | BasePydanticModel,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        expected_statuses: tuple[int, ...] = (200,),
        on_status: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{cls.get_object_url().rstrip('/')}/{action_name.strip('/')}/"
        if on_status is not None:
            on_status(f"Serializing POST {url} payload...")
        payload_json = _payload_json(payload)
        if on_status is not None:
            payload_size = len(json.dumps(payload_json, default=str))
            on_status(f"Serialized POST {url} payload bytes={payload_size}.")
        request_payload = {"json": payload_json}
        if on_status is not None:
            on_status(f"Building API session for POST {url}...")
        session = cls.build_session()
        if on_status is not None:
            on_status(f"Sending HTTP POST {url}...")
        request = data_request if action_name.strip("/").split("/")[-1] in {"read", "run-query", "execute-operation", "execute-transaction"} else make_request
        response = request(
            s=session,
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
            **({"retry_safe": True} if action_name.strip("/").endswith("/read") else {}),
        )
        if on_status is not None:
            on_status(f"Received HTTP {response.status_code} from POST {url}.")
        if response.status_code not in expected_statuses:
            raise_for_response(response, payload=request_payload)
        return response.json()

    @classmethod
    def filter_by_body(
        cls,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **filters: Any,
    ) -> list[MetaTable]:
        operation = f"{cls.__name__}.filter_by_body"
        cls._reject_sdk_context_overrides(filters, operation=operation)
        response_json = cls._post_action(
            "filter",
            {**filters, **cls._sdk_owned_query_context(operation)},
            timeout=timeout,
            expected_statuses=(200,),
        )
        if isinstance(response_json, dict) and isinstance(
            response_json.get("results"),
            list,
        ):
            return [cls(**item) for item in response_json["results"]]
        if isinstance(response_json, list):
            return [cls(**item) for item in response_json]
        raise TypeError("MetaTable.filter_by_body expected a list or paginated response.")

    @pin_api_endpoint
    def _post_detail_action(
        self,
        action_name: str,
        payload: Mapping[str, Any] | BasePydanticModel | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/{action_name.strip('/')}/"
        if payload is None:
            payload_json: dict[str, Any] = {}
        else:
            payload_json = _payload_json(payload)
        request_payload = {"json": payload_json}
        response = make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=request_payload)
        return response.json()

    @pin_api_endpoint
    def patch(
        self,
        time_out: None | int = None,
        *args,
        **kwargs,
    ):
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/"
        operation = f"{type(self).__name__}.patch"
        type(self)._reject_sdk_context_overrides(kwargs, operation=operation)
        payload = {
            "json": serialize_to_json(kwargs),
            "params": type(self)._sdk_owned_query_context(operation),
        }
        response = make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="PATCH",
            url=url,
            payload=payload,
            time_out=time_out,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return type(self)(**response.json())

    @property
    def namespace_names(self) -> list[str]:
        """The names of every namespace this table is in (ADR 0028)."""
        return [namespace.name for namespace in self.namespaces]

    @pin_api_endpoint
    def add_to_namespace(self, *names: str, timeout=None) -> dict[str, Any]:
        """Add this table to existing namespaces; it stays in the ones it is already in.

        Needs ``tables.update`` on the table and ``tables.create`` on each namespace
        (``editor`` or ``owner``). Every role on those namespaces then applies to this
        table. A table an application declares gets its namespaces from the code instead:
        list them in ``__metatable_namespaces__`` and run the migration.
        """
        return self._change_namespaces(add=names, timeout=timeout)

    @pin_api_endpoint
    def remove_from_namespace(self, *names: str, timeout=None) -> dict[str, Any]:
        """Remove this table from namespaces; their roles stop applying to it.

        Needs ``tables.create`` on each namespace. The last namespace can be removed only
        when the table has a direct ``owner``.
        """
        return self._change_namespaces(remove=names, timeout=timeout)

    def _change_namespaces(self, *, add=(), remove=(), timeout=None) -> dict[str, Any]:
        document = self._access_request(
            "POST", "namespaces/changes/", body={"add": list(add), "remove": list(remove)}, timeout=timeout)
        self.namespaces = [MetaTableNamespaceRef(**item) for item in document.get("namespaces") or []]
        return document

    @classmethod
    @pin_api_endpoint
    def destroy_by_uid(
        cls,
        uid: str,
        *,
        full_delete_selected: bool = False,
        full_delete_downstream_tables: bool = False,
        delete_with_no_table: bool = False,
        override_protection: bool = False,
        timeout: int | None = None,
    ):
        if uid in (None, ""):
            raise ValueError(f"{cls.__name__} uid is required for deletion.")
        payload = {
            "params": {
                "full_delete_selected": full_delete_selected,
                "full_delete_downstream_tables": full_delete_downstream_tables,
                "delete_with_no_table": delete_with_no_table,
                "override_protection": override_protection,
                **cls._sdk_owned_query_context(f"{cls.__name__}.delete"),
            }
        }
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="DELETE",
            url=f"{cls.get_object_url().rstrip('/')}/{uid}/",
            payload=payload,
            time_out=timeout,
        )
        raise_for_response(response)
        return response.json() if response.content else None

    def delete(
        self,
        *,
        full_delete_selected: bool = False,
        full_delete_downstream_tables: bool = False,
        delete_with_no_table: bool = False,
        override_protection: bool = False,
        timeout: int | None = None,
    ):
        return type(self).destroy_by_uid(
            self._public_uid(),
            timeout=timeout,
            full_delete_selected=full_delete_selected,
            full_delete_downstream_tables=full_delete_downstream_tables,
            delete_with_no_table=delete_with_no_table,
            override_protection=override_protection,
        )

    @classmethod
    @pin_api_endpoint
    def delete_with_cascade_by_uid(
        cls,
        uid: str,
        *,
        confirm_cascade_delete: bool | None = None,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableCascadeDeleteResponse:
        if uid in (None, ""):
            raise ValueError(f"{cls.__name__} uid is required for cascade deletion.")
        request = MetaTableCascadeDeleteRequest(
            confirm_cascade_delete=confirm_cascade_delete,
            delete_referencing_meta_tables=delete_referencing_meta_tables,
            delete_referencing_time_index_meta_tables=(delete_referencing_time_index_meta_tables),
            override_schema_management_protection=override_schema_management_protection,
        )
        operation = f"{cls.__name__}.delete_with_cascade"
        request_payload: dict[str, Any] = {"json": _payload_json(request)}
        query_context = cls._sdk_owned_query_context(operation)
        if query_context:
            request_payload["params"] = query_context
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=(f"{cls.get_object_url().rstrip('/')}/{uid}/delete-with-cascade/"),
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=request_payload)
        return MetaTableCascadeDeleteResponse.model_validate(response.json())

    def delete_with_cascade(
        self,
        *,
        confirm_cascade_delete: bool | None = None,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableCascadeDeleteResponse:
        return type(self).delete_with_cascade_by_uid(
            self._public_uid(),
            confirm_cascade_delete=confirm_cascade_delete,
            delete_referencing_meta_tables=delete_referencing_meta_tables,
            delete_referencing_time_index_meta_tables=(delete_referencing_time_index_meta_tables),
            override_schema_management_protection=override_schema_management_protection,
            timeout=timeout,
        )

    @classmethod
    def register(
        cls,
        request: MetaTableRegistrationRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> MetaTable:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        unvalidated_payload = _payload_json(request) if request is not None else dict(kwargs)
        if "code_repository_context" in unvalidated_payload:
            raise ValueError(
                "code_repository_context is SDK-controlled and cannot be supplied by the caller."
            )
        payload = MetaTableRegistrationRequest.model_validate(unvalidated_payload)
        payload = _with_current_metatable_code_repository_context(payload)
        response_json = cls._post_action(
            "register",
            payload,
            timeout=timeout,
            expected_statuses=(200, 201),
        )
        return cls(**response_json)

    @classmethod
    @pin_api_endpoint
    def bulk_create(
        cls,
        rows: Sequence[Mapping[str, Any] | BasePydanticModel],
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
    ) -> list[MetaTable]:
        url = f"{cls.get_object_url().rstrip('/')}/"
        if on_status is not None:
            on_status(f"Serializing POST {url} payload...")
        payload_json = _payload_json_sequence(rows)
        _ = [cls.COLLECTION_CREATE_ROW_MODEL.model_validate(row) for row in payload_json]
        payload_json = _with_current_metatable_code_repository_context_collection(payload_json)
        if on_status is not None:
            payload_size = len(json.dumps(payload_json, default=str))
            on_status(f"Serialized POST {url} payload bytes={payload_size}.")
            on_status(f"Building API session for POST {url}...")
        session = cls.build_session()
        request_payload = {"json": payload_json}
        if on_status is not None:
            on_status(f"Sending HTTP POST {url}...")
        response = make_request(
            s=session,
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=request_payload,
            time_out=timeout,
        )
        if on_status is not None:
            on_status(f"Received HTTP {response.status_code} from POST {url}.")
        if response.status_code not in (200, 201):
            raise_for_response(response, payload=request_payload)
        response_json = response.json()
        if not isinstance(response_json, list):
            raise TypeError(f"{cls.__name__}.bulk_create expected a list response.")
        return [cls(**item) for item in response_json]

    @classmethod
    def finalize_managed(
        cls,
        request: ManagedMetaTableFinalizeRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        on_status: Callable[[str], Any] | None = None,
        **kwargs: Any,
    ) -> ManagedMetaTableFinalizeResponse:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else ManagedMetaTableFinalizeRequest(**kwargs)
        if isinstance(payload, Mapping):
            payload = ManagedMetaTableFinalizeRequest(**payload)
        revision_supplied = "alembic_revision" in payload.model_fields_set
        revision = payload.alembic_revision
        payload = _payload_json(_with_current_metatable_code_repository_context(payload))
        if revision_supplied:
            payload["alembic_revision"] = revision
        response_json = cls._post_action(
            "finalize-managed",
            payload,
            timeout=timeout,
            expected_statuses=(200, 409),
            on_status=on_status,
        )
        return ManagedMetaTableFinalizeResponse(**response_json)

    @classmethod
    def validate_contract(
        cls,
        request: MetaTableValidateContractRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableValidateContractRequest(**kwargs)
        return cls._post_action("validate-contract", payload, timeout=timeout)

    def validate_existing_contract(
        self,
        request: MetaTableValidateContractRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        payload = request if request is not None else MetaTableValidateContractRequest(**kwargs)
        return self._post_detail_action(
            "validate-contract",
            payload,
            timeout=timeout,
        )

    @classmethod
    def import_from_data_source(
        cls,
        data_source_uid: str | UUID,
        *,
        relation_names: list[str] | None = None,
        physical_schema: str | None = None,
        namespace: str | None = None,
        exclude_relation_names: list[str] | None = None,
        include_views: bool = True,
        follow_foreign_keys: bool = True,
        refresh_existing: bool = True,
        dry_run: bool = True,
        strict: bool = True,
        timeout=None,
    ) -> dict[str, Any]:
        """Preview or import external definitions; never change the source database."""
        return MetaTable._post_action(
            "import-from-data-source",
            dict(
                data_source_uid=str(data_source_uid),
                relation_names=relation_names,
                physical_schema=physical_schema,
                namespace=namespace,
                exclude_relation_names=exclude_relation_names or [],
                include_views=include_views,
                follow_foreign_keys=follow_foreign_keys,
                refresh_existing=refresh_existing,
                dry_run=dry_run,
                strict=strict,
            ),
            timeout=timeout,
        )

    def read_rows(
        self,
        *,
        columns: list[str] | None = None,
        filters: list[dict] | None = None,
        order_by: list[dict] | None = None,
        limit: int = 100,
        offset: int = 0,
        statement_timeout_ms: int = 15000,
        timeout=None,
    ) -> dict[str, Any]:
        """Read this granted table/view using structured inputs, including read-only sources.

        Columns encrypted in the application process (ADR 0025) are decrypted when
        this process can read their Secret; ``undecrypted_columns`` names the rest.
        """
        page = MetaTable._post_action(
            f"{self._public_uid()}/read",
            dict(
                columns=columns,
                filters=filters or [],
                order_by=order_by or [],
                limit=limit,
                offset=offset,
                statement_timeout_ms=statement_timeout_ms,
            ),
            timeout=timeout,
        )
        if isinstance(page, dict) and isinstance(page.get("rows"), list) and self.columns:
            from .encryption import decrypt_rows
            undecrypted = decrypt_rows(page["rows"], table=self)
            if undecrypted:
                page["undecrypted_columns"] = undecrypted
        return page

    @pin_api_endpoint
    def iter_rows(self, *, columns=None, filters=None, order_by=None, page_size=100,
                  max_rows=None, max_bytes=None, deadline_seconds=None):
        """Yield bounded lists of relation rows; ordering does not imply a snapshot."""
        from .transfer import CollectionBudget
        budget = CollectionBudget(max_rows, max_bytes, deadline_seconds)
        offset = 0
        while True:
            budget.check()
            with budget.window():
                page = self.read_rows(columns=columns, filters=filters, order_by=order_by,
                                      limit=page_size, offset=offset)
            rows = page.get("rows", [])
            budget.add(rows)
            if page.get("has_more") and not rows:
                raise ValueError("Server returned a non-progressing page.")
            if rows:
                yield rows
            if not page.get("has_more"):
                break
            offset += len(rows)

    def introspect(
        self,
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """
        Refresh this MetaTable's physical database shape snapshot.

        This calls the backend ``POST /meta-tables/<uid>/introspect/`` action.
        The backend reads the real physical table through the MetaTable's data
        source, reflects columns, indexes, and constraints, stores that data on
        ``MetaTable.introspection_snapshot``, and returns the full response.

        This method is intended for admin, debugging, and reconciliation
        workflows. Use it when a client needs to inspect what the database
        currently has, diagnose catalog/physical drift, or refresh metadata
        after an out-of-band DDL change. It is not required for normal reads,
        writes, registration, or migration-first application startup.

        Returns:
            Backend response containing ``ok``, ``meta_table_uid``, and
            ``introspection_snapshot``. When the snapshot is an object, this
            instance's ``introspection_snapshot`` attribute is updated in place.
        """
        response_json = self._post_detail_action("introspect", timeout=timeout)
        snapshot = response_json.get("introspection_snapshot")
        if isinstance(snapshot, dict):
            self.introspection_snapshot = snapshot
        return response_json

    @pin_api_endpoint
    def get_impact(
        self,
        *,
        action: MetaTableImpactAction,
        delete_referencing_meta_tables: bool = True,
        delete_referencing_time_index_meta_tables: bool = True,
        override_schema_management_protection: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> MetaTableImpact:
        """
        Preview what an action on this table reaches and whether you may run it.

        The API computes the graph from the catalog, foreign-key actions and your
        effective database privileges; nothing changes. ``delete_rows`` and
        ``update_keys`` follow ``CASCADE``, ``SET NULL`` and ``SET DEFAULT`` actions.
        ``drop_table`` previews ``delete_with_cascade`` with the same options, using
        the planner that the confirmed delete runs.

        Returns:
            ``MetaTableImpact`` with ``allowed``, every blocker, and the nodes and
            edges a UI can render. Tables you cannot view appear as opaque
            ``hidden`` nodes.
        """
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/impact/"
        payload = {
            "params": serialize_to_json(
                {
                    "action": action,
                    "delete_referencing_meta_tables": delete_referencing_meta_tables,
                    "delete_referencing_time_index_meta_tables": (
                        delete_referencing_time_index_meta_tables
                    ),
                    "override_schema_management_protection": override_schema_management_protection,
                }
            )
        }
        response = make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="GET",
            url=url,
            payload=payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return MetaTableImpact.model_validate(response.json())

    @pin_api_endpoint
    def get_schema_graph(
        self,
        *,
        depth: int = 1,
        include_incoming: bool = False,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """
        Return the MetaTable foreign-key schema graph rooted at this table.

        The graph is the client API for dependency analysis. Outgoing edges are
        foreign keys declared by this table. When ``include_incoming`` is true,
        the response also includes visible tables that depend on this table.

        Args:
            depth: Relationship traversal depth. The backend clamps this to its
                supported range.
            include_incoming: Include inbound relationships where another
                visible MetaTable has a foreign key targeting this table.
            timeout: Optional request timeout in seconds or ``requests`` timeout
                tuple form.

        Returns:
            A dictionary with ``root_uid``, ``depth``, ``include_incoming``,
            ``nodes``, and ``edges``. Inbound dependencies are edges where
            ``edge["target_uid"] == self.uid``; the dependent table UID is
            ``edge["source_uid"]``.
        """
        url = f"{type(self).get_object_url().rstrip('/')}/{self._public_uid()}/schema-graph/"
        payload = {
            "params": serialize_to_json(
                {
                    "depth": depth,
                    "include_incoming": include_incoming,
                }
            )
        }
        response = make_request(
            s=type(self).build_session(),
            loaders=type(self).LOADERS,
            r_type="GET",
            url=url,
            payload=payload,
            time_out=timeout,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        return response.json()

    @pin_api_endpoint
    def run_query(
        self,
        sql: str,
        *,
        max_rows: int | None = None,
        statement_timeout_ms: int | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """Run read-only SQL on this table's DataSource under the caller's grants.

        ``max_rows`` and ``statement_timeout_ms`` override the API's defaults
        (1000 rows, 15 s); the API caps them at 10000 rows and 60 s.
        """
        if self.uid is None:
            raise ValueError(f"{type(self).__name__} must have a uid before running a query.")

        sql = str(sql or "").strip()
        if not sql:
            raise ValueError("sql is required.")

        cls = type(self)
        url = f"{cls.get_object_url().rstrip('/')}/run-query/"
        body: dict[str, Any] = {"sql": sql, "data_source_uid": str(self.data_source_uid)}
        limits = {
            name: value
            for name, value in (("max_rows", max_rows), ("statement_timeout_ms", statement_timeout_ms))
            if value is not None
        }
        if limits:
            body["limits"] = limits
        payload = {"json": body}
        response = data_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload=payload,
            time_out=timeout,
        )

        try:
            data = response.json()
        except Exception:
            data = None

        if isinstance(data, dict) and "ok" in data:
            return data

        raise_for_response(response, payload=payload)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def column_search(cls, q: str, **filters):
        q = (q or "").strip()
        if not q:
            raise ValueError("q is required")
        operation = f"{cls.__name__}.column_search"
        cls._reject_sdk_context_overrides(filters, operation=operation)

        payload = {
            "params": serialize_to_json(
                {"q": q, **filters, **cls._sdk_owned_query_context(operation)}
            )
        }
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=f"{cls.get_object_url().rstrip('/')}/column-search/",
            payload=payload,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)

        return cls._deserialize_search_response(response.json())

    @classmethod
    @pin_api_endpoint
    def search(cls, q: str, *, limit: int = 20, **filters) -> "TableSearchResult":
        """Rank the tables you can read by meaning and columns.

        ``q`` is a short English noun phrase such as ``"bond prices"``. ``filters``
        are the list filters (``namespace``, ``labels__in`` and so on). Each hit
        carries the table, its fused score and the columns whose words matched;
        ``semantic`` is false while the API's embedding model is unavailable.
        """
        q = (q or "").strip()
        if not q:
            raise ValueError("q is required")
        operation = f"{cls.__name__}.search"
        cls._reject_sdk_context_overrides(filters, operation=operation)
        payload = {
            "params": serialize_to_json(
                {"q": q, "limit": limit, **filters, **cls._sdk_owned_query_context(operation)}
            )
        }
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=f"{cls.get_object_url().rstrip('/')}/search/",
            payload=payload,
        )
        if response.status_code != 200:
            raise_for_response(response, payload=payload)
        data = response.json()
        return TableSearchResult(
            q=data["q"],
            semantic=data["semantic"],
            hits=[
                TableSearchHit(
                    table=cls(**item["table"]),
                    score=item["score"],
                    matched_columns=item["matched_columns"],
                )
                for item in data["results"]
            ],
        )

    @classmethod
    def execute_transaction(
        cls,
        transaction: MetaTableCompiledSQLTransaction | Mapping[str, Any],
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """Run compiled write statements in order in one database transaction.

        The API commits after the last statement and rolls back every statement on
        any error. It returns the last statement's rows in the ``execute_operation``
        response shape. A statement that misses its ``expect_rows`` raises
        ``MetaTableTransactionGuardError`` (HTTP 409); database errors raise
        ``BadRequestError`` (HTTP 400) with ``statement_index`` in their payload.
        PostgreSQL and SQLite DataSources only (ADR 0026).
        """
        payload = (
            transaction
            if isinstance(transaction, MetaTableCompiledSQLTransaction)
            else MetaTableCompiledSQLTransaction(**transaction)
        )
        try:
            return cls._post_action(
                "execute-transaction",
                payload,
                timeout=timeout,
                expected_statuses=(200,),
            )
        except ConflictError as exc:
            body = exc.payload if isinstance(exc.payload, Mapping) else {}
            detail = body.get("detail")
            if not isinstance(detail, Mapping) or detail.get("code") != MetaTableTransactionGuardError.code:
                raise
            raise MetaTableTransactionGuardError(
                str(detail.get("detail") or MetaTableTransactionGuardError.code),
                statement_index=detail.get("statement_index"),
                label=detail.get("label"),
                expect_rows=detail.get("expect_rows"),
                row_count=detail.get("row_count"),
                response=exc.response,
                payload=exc.payload,
            ) from exc

    @classmethod
    def execute_operation(
        cls,
        operation: MetaTableCompiledSQLOperation | Mapping[str, Any],
        *,
        timeout: int | float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        from .transfer import CollectionBudget
        budget = CollectionBudget()
        payload = (
            operation
            if isinstance(operation, MetaTableCompiledSQLOperation)
            else MetaTableCompiledSQLOperation(**operation)
        )
        response = cls._post_action(
            "execute-operation",
            payload,
            timeout=timeout,
            expected_statuses=(200,),
        )
        if payload.operation != "select":
            return response

        rows = response.get("rows")
        if not isinstance(rows, list):
            return response

        budget.add(rows)
        requested_max_rows = payload.limits.max_rows
        if len(rows) >= requested_max_rows:
            return response

        pagination = response.get("pagination") or {}
        has_more = bool(pagination.get("has_more"))
        next_offset = pagination.get("next_offset")
        if not has_more or next_offset in (None, ""):
            return response

        accumulated_rows = list(rows)
        last_pagination = pagination
        while (
            has_more
            and next_offset not in (None, "")
            and len(accumulated_rows) < requested_max_rows
        ):
            remaining_rows = requested_max_rows - len(accumulated_rows)
            next_payload = payload.model_copy(deep=True)
            next_payload.limits.offset = int(next_offset)
            next_payload.limits.max_rows = remaining_rows
            page_response = cls._post_action(
                "execute-operation",
                next_payload,
                timeout=timeout,
                expected_statuses=(200,),
            )
            page_rows = page_response.get("rows") or []
            if not isinstance(page_rows, list) or not page_rows:
                last_pagination = page_response.get("pagination") or {}
                break

            budget.add(page_rows[:remaining_rows])
            accumulated_rows.extend(page_rows[:remaining_rows])
            last_pagination = page_response.get("pagination") or {}
            has_more = bool(last_pagination.get("has_more"))
            next_offset = last_pagination.get("next_offset")

        response["rows"] = accumulated_rows
        response["row_count"] = len(accumulated_rows)
        response["max_rows"] = requested_max_rows
        response["truncated"] = bool(last_pagination.get("has_more"))
        response["pagination"] = {
            "limit": requested_max_rows,
            "offset": payload.limits.offset,
            "returned_count": len(accumulated_rows),
            "has_more": bool(last_pagination.get("has_more")),
            "next_offset": last_pagination.get("next_offset"),
        }
        return response


# Global executor (or you could define one on your class)
_executor = concurrent.futures.ThreadPoolExecutor(max_workers=5)




class AlreadyExist(Exception):
    pass


class TimeIndexTableUpdateDoesNotExist(Exception):
    pass


def _hydrated_output_table(table_update: Any) -> Any:
    """The update's output table with its columns, read once when only its UID is known.

    Encrypted columns (ADR 0025) are found in the catalog's column contracts, so a
    write must know them before any row leaves the process.
    """
    output_table = getattr(table_update, "output_table", None)
    if output_table is None or isinstance(output_table, str | UUID):
        uid = output_table if output_table is not None else getattr(table_update, "output_table_uid", None)
        if uid in (None, ""):
            return None
        output_table = TimeIndexMetaTable.get_by_uid(str(uid))
        if hasattr(table_update, "output_table"):
            table_update.output_table = output_table
    return output_table


class TimeIndexedProfileDoesNotExist(Exception):
    pass


class UpdateNodeRef(TypedDict):
    uid: str
    node_type: str
    update_hash: str
    physical_table_name: str | None


def _require_public_uid(obj: Any, object_name: str) -> str:
    uid = getattr(obj, "uid", None)
    if uid in (None, ""):
        raise ValueError(f"{object_name} must have a uid before calling this endpoint.")
    return str(uid)


class BaseColumnMetaData(BasePydanticModel):
    column_name: str = Field(
        ..., max_length=63, description="Name of the column in the TimeIndexMetaTable contract"
    )
    dtype: str = Field(
        ...,
        max_length=100,
        description="Portable data type from the TimeIndexMetaTable contract",
    )
    label: str | None = Field(None, max_length=250, description="Human‐readable label")
    description: str | None = Field(None, description="Longer description of the column")
    encryption: dict[str, Any] | None = Field(
        None, description="Set when values are encrypted in the application process (ADR 0025)."
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_contract_aliases(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("column_name") in (None, "") and data.get("name") not in (None, ""):
            data["column_name"] = data["name"]
        if data.get("dtype") in (None, "") and data.get("data_type") not in (None, ""):
            data["dtype"] = data["data_type"]
        data.pop("name", None)
        data.pop("data_type", None)
        return data

    @field_validator("dtype")
    @classmethod
    def _normalize_dtype(cls, value: str) -> str:
        return normalize_dtype_token(value, remote=False, allow_naive_datetime=True)


class ColumnMetaData(BaseColumnMetaData, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    source_config_id: int | None = Field(
        None,
        description="Backend primary key for the time-indexed profile projection",
    )


class TimeIndexMetaTableRegistrationRequest(BasePydanticModel):
    model_config = ConfigDict(extra="forbid")

    data_source_uid: str = Field(..., description="Public uid of the storage data source")
    physical_schema: str | None = Field(
        None,
        description=(
            "Physical database schema. This must match table_contract.physical.schema "
            "when both are provided."
        ),
    )
    identifier: str | None = Field(
        None,
        description=(
            "Optional published storage identifier. Non-empty values are "
            "unique per catalog."
        ),
    )
    namespaces: list[str] = Field(
        default_factory=list, description="Every namespace the table is created in (ADR 0028)."
    )
    description: str | None = Field(None, description="Optional storage description")
    labels: list[str] = Field(default_factory=list)
    protect_from_deletion: bool = False
    schema_management: SchemaManagementRequest | dict[str, Any] | None = Field(
        None,
        description=(
            "Formal schema lifecycle ownership contract. Use "
            "mode='alembic_managed' for time-indexed MetaTables created by "
            "an Alembic provider."
        ),
    )
    provisioning: dict[str, Any] = Field(
        default_factory=lambda: {"create_table": True, "if_not_exists": True}
    )
    time_index_name: str = Field(..., description="Canonical timestamp column name")
    cadence: str | None = Field(
        None,
        max_length=32,
        description=(
            "Optional time-indexed cadence token such as 1m, 5m, 1h, 1d, 1w, 1mo, 1q, or 1y."
        ),
    )
    table_contract: dict[str, Any] = Field(
        ...,
        description="Inherited MetaTable contract; owns table and column identity.",
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_flat_table_shape_fields(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        data.pop("storage_hash", None)
        forbidden = [
            field
            for field in ("columns", "index_names", "foreign_keys", "storage_layout")
            if field in data
        ]
        if forbidden:
            raise ValueError(
                "Time-indexed MetaTable registration uses table_contract for table shape. "
                f"Do not submit flat fields: {forbidden}."
            )
        table_contract = data.get("table_contract")
        if not isinstance(table_contract, Mapping):
            return data
        if "dynamic_table" in table_contract:
            raise ValueError(
                "Time-indexed MetaTable storage fields are first-class fields; do not nest "
                "dynamic_table inside table_contract."
            )
        forbidden_contract_fields = [
            field
            for field in ("index_names", "storage_layout", "physical_index_plan")
            if field in table_contract
        ]
        if forbidden_contract_fields:
            raise ValueError(
                "table_contract must be a MetaTable contract. Remove "
                f"time-indexed storage fields: {forbidden_contract_fields}."
            )
        normalized_contract = dict(table_contract)
        normalized_contract["table_kind"] = "time_indexed"
        normalized_contract.setdefault("version", "relational-table.v1")
        normalized_contract.setdefault("physical", {})
        data["table_contract"] = normalized_contract
        return data

    @model_validator(mode="after")
    def _normalize_physical_schema(self) -> TimeIndexMetaTableRegistrationRequest:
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

    @model_validator(mode="after")
    def _validate_lifecycle_intent(self) -> TimeIndexMetaTableRegistrationRequest:
        self.schema_management, self.provisioning = _normalize_registration_lifecycle(
            management_mode="platform_managed",
            schema_management=self.schema_management,
            provisioning=self.provisioning,
        )
        return self

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)


def _payload_get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _column_contracts_from_dtype_map(
    column_dtypes_map: Mapping[str, Any],
    *,
    index_names: Sequence[str] | None = None,
    remote: bool,
    allow_naive_datetime: bool,
) -> list[dict[str, Any]]:
    normalized_dtypes = normalize_column_dtypes_map(
        column_dtypes_map,
        remote=remote,
        allow_naive_datetime=allow_naive_datetime,
    )
    index_name_set = {str(name) for name in (index_names or [])}
    return [
        {
            "name": str(column_name),
            "data_type": dtype,
            "nullable": str(column_name) not in index_name_set,
            "primary_key": False,
            "unique": False,
            "ordinal_position": position,
        }
        for position, (column_name, dtype) in enumerate(normalized_dtypes.items())
    ]


def _normalize_time_indexed_column_contracts(
    columns: Sequence[Mapping[str, Any] | Any],
    *,
    remote: bool,
    allow_naive_datetime: bool,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for position, column in enumerate(columns):
        name = _payload_get(column, "name") or _payload_get(column, "column_name")
        data_type = _payload_get(column, "data_type") or _payload_get(column, "dtype")
        if name in (None, ""):
            raise ValueError("TimeIndexMetaTable column contracts require a non-empty name.")
        if data_type in (None, ""):
            raise ValueError(f"TimeIndexMetaTable column {name!r} requires a data_type.")
        normalized.append(
            {
                "name": str(name),
                "data_type": normalize_dtype_token(
                    str(data_type),
                    remote=remote,
                    allow_naive_datetime=allow_naive_datetime,
                ),
                "backend_type": _payload_get(column, "backend_type"),
                "nullable": bool(_payload_get(column, "nullable", True)),
                "primary_key": bool(_payload_get(column, "primary_key", False)),
                "unique": bool(_payload_get(column, "unique", False)),
                "ordinal_position": int(_payload_get(column, "ordinal_position", position) or 0),
                "description": _payload_get(column, "description"),
                "label": _payload_get(column, "label"),
            }
        )
    return normalized


def _column_dtype_map_from_contracts(
    columns: Sequence[Mapping[str, Any] | Any],
    *,
    remote: bool,
    allow_naive_datetime: bool,
) -> dict[str, str]:
    return {
        column["name"]: column["data_type"]
        for column in _normalize_time_indexed_column_contracts(
            columns,
            remote=remote,
            allow_naive_datetime=allow_naive_datetime,
        )
    }


class TimeIndexedProfileBase:
    column_dtypes_map: dict[str, Any] = Field(
        default_factory=dict,
        description="Derived dtype map projected from canonical MetaTable columns",
    )
    columns: list[MetaTableColumnPayload] = Field(default_factory=list)
    index_names: list

    @model_validator(mode="before")
    @classmethod
    def _derive_column_dtypes_map_from_columns(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("column_dtypes_map"):
            return data
        columns = data.get("columns")
        if isinstance(columns, Sequence) and not isinstance(columns, (str, bytes, bytearray)):
            data["column_dtypes_map"] = {
                str(_payload_get(column, "name") or _payload_get(column, "column_name")): (
                    _payload_get(column, "data_type") or _payload_get(column, "dtype")
                )
                for column in columns
                if _payload_get(column, "name") or _payload_get(column, "column_name")
            }
        return data

    @field_validator("column_dtypes_map")
    @classmethod
    def _normalize_column_dtypes_map(cls, value: dict[str, Any]) -> dict[str, str]:
        return normalize_column_dtypes_map(value, remote=False, allow_naive_datetime=True)


class TimeIndexedProfile(TimeIndexedProfileBase, BasePydanticModel):
    """Read-only TimeIndexMetaTable profile.

    This is a value object returned by TimeIndexMetaTable responses. It is not a
    public REST resource; operations such as stats reads and column metadata
    updates are routed through TimeIndexMetaTable.
    """

    time_index_meta_table_uid: str | None = Field(
        None, description="Canonical public uid of the related TimeIndexMetaTable"
    )
    time_index_name: str = Field(..., max_length=100, description="Time index name")
    cadence: str | None = Field(
        None,
        max_length=32,
        description="Optional declared cadence for the time-indexed table.",
    )
    last_time_index_value: datetime.datetime | None = Field(
        None, description="Last time index value"
    )
    earliest_index_value: datetime.datetime | None = Field(None, description="Earliest index value")
    storage_layout: dict[str, Any] | None = Field(
        None, description="Server-derived logical storage layout"
    )
    physical_index_plan: dict[str, Any] | None = Field(
        None, description="Server-rendered physical index plan"
    )

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)

    multi_index_stats: dict[str, Any] | None = Field(
        None, description="Canonical multi-index progress statistics"
    )
    multi_index_column_stats: dict[str, Any] | None = Field(
        None, description="Column-level multi-index statistics"
    )
    columns_metadata: list[ColumnMetaData] | None = None

    column_index_names: list | None = [None]


class TableUpdateNode(BasePydanticModel):
    model_config = ConfigDict(extra="forbid")

    uid: str | None = Field(None, description="Public uid of this update node")
    update_hash: str = Field(..., max_length=63, description="Max length of PostgreSQL table name")
    build_configuration: dict[str, Any] = Field(..., description="Configuration in JSON format")
    ogm_dependencies_linked: bool = Field(default=False, description="OGM dependencies linked flag")
    upstream_update_dependencies: list[TableUpdateNode] | None = Field(
        None,
        description="Optional serialized upstream update dependencies.",
    )
    all_dependencies_update_priority: list[dict[str, Any]] | None = Field(
        None,
        description="Optional serialized dependency priority payloads.",
    )

    @field_validator("build_configuration", mode="before")
    @classmethod
    def _require_canonical_build_configuration(cls, value: Any) -> Any:
        from metatables.updaters.configuration import (
            validate_canonical_configuration,
        )

        validate_canonical_configuration(value)
        return value

    def _public_uid(self) -> str:
        return _require_public_uid(self, self.__class__.__name__)


class TimeIndexTableUpdate(TableUpdateNode, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    model_config = ConfigDict(extra="forbid")
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "uid": ["in", "exact"],
        "update_hash": ["exact"],
        "output_table__uid": ["exact", "in"],
        "output_table__data_source__uid": ["exact", "in"],
        "output_table__namespace": ["contains", "in", "isnull"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "uid",
        "uid__in": "uid",
        "output_table__uid": "uid",
        "output_table__uid__in": "uid",
        "output_table__data_source__uid": "uid",
        "output_table__data_source__uid__in": "uid",
    }
    READ_QUERY_PARAMS: ClassVar[dict[str, str]] = {
        "include_relations_detail": "bool",
    }
    READ_QUERY_PARAM_DESCRIPTIONS: ClassVar[dict[str, str]] = {
        "include_relations_detail": (
            "Expand related objects in the serializer response. "
            "This changes response detail only and does not change which rows are returned."
        ),
    }

    NODE_TYPE: ClassVar[str] = "time_index_table_update"

    output_table: str | UUID | TimeIndexMetaTable
    labels: list[str] = Field(
        default_factory=list,
        description=(
            "Catalog labels  "
            "These are helpers for grouping and discovery only and do not change runtime behavior or functionality."
        ),
    )
    description: str | None = Field(None, description="Optional HTML description")
    table_updater_source_code_git_hash: str | None = None
    table_updater_source_code: str | None = None
    update_details: TimeIndexTableUpdateDetails | None = None

    @property
    def data_source_uid(self):
        if isinstance(self.output_table, str | UUID):
            return None
        data_source = self.output_table.data_source
        if isinstance(data_source, str):
            return data_source
        if isinstance(data_source, dict):
            return data_source.get("uid")
        return getattr(data_source, "uid", None)

    @classmethod
    @pin_api_endpoint
    def get_or_create(cls, **kwargs):
        if "current_code_repository_branch_uid" in kwargs:
            raise ValueError(
                "current_code_repository_branch_uid is SDK-controlled and cannot be supplied by the caller."
            )
        from metatables.updaters.configuration import (
            reject_legacy_configuration,
            validate_canonical_configuration,
        )

        reject_legacy_configuration(kwargs)
        required_fields = {"update_hash", "output_table_uid", "build_configuration"}
        missing_fields = sorted(required_fields.difference(kwargs))
        if missing_fields:
            raise ValueError(
                "TimeIndexTableUpdate.get_or_create requires canonical fields: "
                f"{', '.join(missing_fields)}."
            )
        if "output_table" in kwargs:
            raise ValueError(
                "TimeIndexTableUpdate.get_or_create accepts output_table_uid, not output_table."
            )
        for field_name in ("update_hash", "output_table_uid"):
            if kwargs[field_name] in (None, ""):
                raise ValueError(
                    f"TimeIndexTableUpdate.get_or_create requires a non-empty {field_name}."
                )
        validate_canonical_configuration(kwargs["build_configuration"])

        url = cls.get_object_url() + "/get-or-create/"
        kwargs = serialize_to_json(kwargs)
        payload = {"json": kwargs}
        s = cls.build_session()
        r = make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code not in [200, 201]:
            raise_for_response(r)

        data = r.json()

        return cls(**data)

    @pin_api_endpoint
    def get_logs(self, *, level=None, event=None, start_time=None, end_time=None, limit=50, cursor=None):
        """Read a bounded page through the connected API's active log adapter."""
        return _resource_logs(self, dict(level=level, event=event, start_time=start_time,
            end_time=end_time, limit=limit, cursor=cursor))

    @pin_api_endpoint
    def set_start_of_execution(self, **kwargs):
        s = self.build_session()
        base_url = self.get_object_url()
        payload = {"json": kwargs}
        url = f"{base_url}/{self._public_uid()}/set-start-of-execution/"
        r = make_request(
            s=s, loaders=self.LOADERS, r_type="PATCH", url=url, payload=payload, accept_gzip=True
        )
        if r.status_code == 409:
            try:
                body = r.json()
            except ValueError:
                body = None
            detail = body.get("detail") if isinstance(body, Mapping) else None
            if isinstance(detail, Mapping) and detail.get("code") == UpdateExecutionActiveError.code:
                raise UpdateExecutionActiveError(
                    str(detail.get("message") or UpdateExecutionActiveError.code),
                    run_uid=detail.get("execution_run_uid"), response=r, payload=body)
            if isinstance(detail, Mapping) and detail.get("code") == RunPlanDiffersError.code:
                raise RunPlanDiffersError(
                    str(detail.get("message") or RunPlanDiffersError.code), response=r, payload=body)
        if r.status_code != 201:
            raise Exception(f"Error in request {r.text}")

        result = r.json()
        multi_index_stats = result.get("multi_index_stats") or {}
        global_index_progress = (
            result.get("global_index_progress")
            or multi_index_stats.get("_GLOBAL_")
            or multi_index_stats.get("global_index_progress")
        )
        index_progress = result.get("index_progress") or multi_index_stats.get("index_progress")
        index_min = result.get("index_min") or multi_index_stats.get("index_min")

        table_update_run = TableUpdateRun(
            **result["table_update_run"],
            update_statistics=UpdateStatistics(
                global_index_progress=global_index_progress,
                index_progress=index_progress,
                index_min=index_min,
                multi_index_column_stats=result.get("multi_index_column_stats"),
            ),
            upstream_update_uids=result.get("upstream_update_uids"),
        )
        return table_update_run

    @pin_api_endpoint
    def set_end_of_execution(
        self, table_update_run_uid: str, timeout=None, threaded_request=True, **kwargs
    ):
        s = self.build_session()
        url = self.get_object_url() + f"/{self._public_uid()}/set-end-of-execution/"
        if table_update_run_uid in (None, ""):
            raise ValueError("TableUpdateRun uid is required to end execution.")
        kwargs.update(dict(table_update_run_uid=str(table_update_run_uid)))
        payload = {"json": kwargs}

        def _do_request():
            r = make_request(
                s=s,
                loaders=self.LOADERS,
                r_type="PATCH",
                url=url,
                payload=payload,
                time_out=timeout,
            )
            if r.status_code != 200:
                raise Exception("Error in request")
            return r

        if threaded_request:
            # Submit the request to an executor. The returned Future will be non-blocking.
            future = _executor.submit(copy_context().run, _do_request)

            # Optionally, attach a callback to log failures. (Exceptions will also be
            # re-raised when someone calls future.result().)
            def _handle_exception(fut):
                try:
                    fut.result()  # This will re-raise any exception caught in _do_request.
                except Exception as e:
                    logger.exception("set_end_of_execution: request failed: %s", e)

            future.add_done_callback(_handle_exception)
            return future
        else:
            # Synchronous execution that will raise exceptions inline.
            return _do_request()

    @classmethod
    @pin_api_endpoint
    def batch_set_end_of_execution(cls, update_map: dict, timeout=None):
        s = cls.build_session()
        url = f"{cls.get_object_url()}/batch-set-end-of-execution/"
        payload = {"json": {"update_map": update_map}}
        r = make_request(
            s=s, loaders=cls.LOADERS, r_type="PATCH", url=url, payload=payload, time_out=timeout
        )
        if r.status_code != 200:
            raise Exception("Error in request ")

    @classmethod
    @pin_api_endpoint
    def set_last_update_index_time(cls, output_table, timeout=None):
        s = cls.build_session()
        output_table_uid = output_table["uid"]
        url = cls.get_object_url() + f"/{output_table_uid}/set-last-update-index-time/"
        r = data_request(s=s, loaders=cls.LOADERS, r_type="GET", url=url, time_out=timeout)

        if r.status_code == 404:
            raise TimeIndexedProfileDoesNotExist

        if r.status_code != 200:
            raise Exception(
                f"Failed to update last time index for output table {output_table_uid}: {r.text}"
            )
        return r

    @pin_api_endpoint
    def set_last_update_index_time_from_update_stats(
        self,
        *,
        global_index_progress: dict[str, Any] | None = None,
        index_progress: dict[str, Any] | None = None,
        index_min: dict[str, Any] | None = None,
        multi_index_stats: dict[str, Any] | None = None,
        multi_index_column_stats: dict[str, Any] | None = None,
        timeout=None,
    ) -> TimeIndexTableUpdate:
        s = self.build_session()
        url = (
            self.get_object_url()
            + f"/{self._public_uid()}/set-last-update-index-time-from-update-stats/"
        )

        compressed_b64 = compressed_update_statistics(
            global_index_progress=global_index_progress,
            index_progress=index_progress,
            index_min=index_min,
            multi_index_stats=multi_index_stats,
            multi_index_column_stats=multi_index_column_stats,
        )
        payload = dict(
            json={
                "data": compressed_b64, # compres
            }
        )

        r = make_request(
            s=s, loaders=self.LOADERS, payload=payload, r_type="POST", url=url, time_out=timeout
        )

        if r.status_code == 404:
            raise TimeIndexedProfileDoesNotExist

        if r.status_code != 200:
            raise Exception(f"{self.update_hash}{r.text}")
        return TimeIndexTableUpdate(**r.json())

    @classmethod
    @pin_api_endpoint
    def create_table_update_run(cls, *args, **kwargs):
        s = cls.build_session()
        base_url = cls.get_object_url("TableUpdateRun")
        data = serialize_to_json(kwargs)
        payload = {
            "json": data,
        }
        r = make_request(
            s=s, loaders=cls.LOADERS, r_type="POST", url=f"{base_url}/", payload=payload
        )
        if r.status_code != 201:
            raise Exception(f"Error in request {r.url} {r.text}")
        return TableUpdateRun(**r.json())

    @pin_api_endpoint
    def get_all_dependencies_update_priority(self, timeout=None) -> pd.DataFrame:
        s = self.build_session()
        url = self.get_object_url() + f"/{self._public_uid()}/get-all-dependencies-update-priority/"
        r = make_request(s=s, loaders=self.LOADERS, r_type="GET", url=url, time_out=timeout)
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")

        depth_df = pd.DataFrame(r.json())
        if not depth_df.empty:
            if "update_node_uid" not in depth_df.columns:
                raise ValueError("Dependency priority response requires canonical update_node_uid.")

        return depth_df

    @pin_api_endpoint
    def clear_dependencies(self, timeout=None) -> dict[str, Any] | None:
        url = self.get_object_url() + f"/{self._public_uid()}/dependencies/"
        r = make_request(
            s=self.build_session(),
            loaders=self.LOADERS,
            r_type="DELETE",
            url=url,
            time_out=timeout,
        )
        if r.status_code not in (200, 204):
            raise_for_response(r)
        if not r.content:
            return None
        return r.json()

    def get_data_between_dates_from_api(self, *args, **kwargs):
        return self.output_table.get_data_between_dates_from_api(*args, **kwargs)

    @classmethod
    @pin_api_endpoint
    def post_data_frame_in_chunks(
        cls,
        serialized_data_frame: pd.DataFrame,
        chunk_size: int = 10_000,
        table_update: TimeIndexTableUpdate = None,
        data_source: str = None,
        index_names: list = None,
        time_index_name: str = "timestamp",
        overwrite: bool = False,
        column_dtypes_map: Mapping[str, Any] | None = None,
        *,
        operation_id: str | None = None,
        retry_failed: bool = False,
        deadline_seconds: float = 60,
        update_statistics: str | None = None,
        on_statistics: Callable[[dict], Any] | None = None,
    ):
        """Upload sequential bounded chunks. Retain operation_id for restart recovery.

        Each chunk commits independently. Errors carry operation_id, chunk_key,
        and completed_chunks; inspect upload_receipt before replaying uncertainty.
        ``update_statistics`` (``compressed_update_statistics``) rides with the last
        chunk, which merges it; ``on_statistics`` receives that chunk's answer, the
        table's statistics after the upload (MetaTables #154).
        """
        from .encryption import encrypt_frame
        from .upload import upload_frame
        output_table = _hydrated_output_table(table_update)
        serialized_data_frame = encrypt_frame(serialized_data_frame, table=output_table)
        prepare = None
        if column_dtypes_map is not None:
            prepare = lambda frame: prepare_dataframe_for_remote_write(
                frame, column_dtypes_map=column_dtypes_map, time_index_name=time_index_name)
        return upload_frame(cls, serialized_data_frame,
            update_uid=_require_public_uid(table_update, "TimeIndexTableUpdate"),
            chunk_size=chunk_size, overwrite=overwrite, prepare=prepare,
            operation_id=operation_id, retry_failed=retry_failed, deadline_seconds=deadline_seconds,
            update_statistics=update_statistics, on_statistics=on_statistics)

    @pin_api_endpoint
    def upload_receipt(self, chunk_key: str) -> dict:
        """Inspect this caller's retained chunk outcome under current table permissions."""
        response = data_request(s=self.build_session(), loaders=self.LOADERS, r_type="GET",
            url=self.get_object_url() + f"/{self._public_uid()}/upload-receipts/{chunk_key}/",
            retry_safe=True)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @pin_api_endpoint
    def reconcile_upload_receipt(self, chunk_key: str, *, outcome: str, evidence: str) -> dict:
        """Admin-only attestation after verifying applied/not_applied through table reads."""
        response = data_request(s=self.build_session(), loaders=self.LOADERS, r_type="POST",
            url=self.get_object_url() + f"/{self._public_uid()}/upload-receipts/{chunk_key}/reconcile/",
            payload={"json": {"outcome": outcome, "evidence": evidence}})
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @classmethod
    @pin_api_endpoint
    def get_table_updates_and_set_updates(
        cls,
        update_nodes: Sequence[UpdateNodeRef],
        update_details_kwargs: Mapping[str, Any],
        update_priority_dict: Mapping[str, int] | None,
    ):
        """
        {'local_hash_id__in': [{'update_hash': 'equitybarstest_97018e7280c1bad321b3f4153cc7e986', 'data_source_uid': '...'},
        :param local_hash_id__in:
        :param update_details_kwargs:
        :param update_priority_dict:
        :return:
        """
        base_url = cls.get_object_url()
        s = cls.build_session()
        payload = {
            "json": dict(
                update_nodes=list(update_nodes),
                update_details_kwargs=update_details_kwargs,
                update_priority_dict=update_priority_dict,
            )
        }
        url = f"{base_url}/get-table-updates-and-set-updates/"
        r = make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")
        response_json = r.json()
        time_indexed_profile_map = {
            str(k): TimeIndexedProfile(**v) if v is not None else v
            for k, v in response_json["time_indexed_profile_map"].items()
        }
        state_data = {
            str(k): TimeIndexTableUpdateDetails(**v) for k, v in response_json["state_data"].items()
        }
        all_index_stats = {str(k): v for k, v in response_json["all_index_stats"].items()}
        table_updates = [TimeIndexTableUpdate(**v) for v in response_json["table_updates"]]
        return UpdateBatchResponse[
            TimeIndexTableUpdate,
            TimeIndexTableUpdateDetails,
            TimeIndexedProfile,
        ](
            time_indexed_profile_map=time_indexed_profile_map,
            state_data=state_data,
            all_index_stats=all_index_stats,
            table_updates=table_updates,
        )

    @pin_api_endpoint
    def connect_update_dependency(self, upstream_update_uid: str):
        url = self.get_object_url() + f"/{self._public_uid()}/update-dependencies/"
        s = self.build_session()
        payload = dict(
            json={
                "upstream_update_uid": str(upstream_update_uid),
            }
        )
        r = make_request(s=s, loaders=self.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code != 204:
            raise Exception(f"Error in request {r.text}")

    @pin_api_endpoint
    def connect_table_dependency(self, time_index_meta_table_uid: str, timeout=None):
        url = self.get_object_url() + f"/{self._public_uid()}/table-dependencies/"
        s = self.build_session()
        payload = dict(
            json={
                "time_index_meta_table_uid": str(time_index_meta_table_uid),
            }
        )
        r = make_request(
            s=s, loaders=self.LOADERS, r_type="POST", url=url, time_out=timeout, payload=payload
        )
        if r.status_code != 204:
            raise Exception(f"Error in request {r.text}")

    @classmethod
    def _break_pandas_dataframe(
        cls,
        data_frame: pd.DataFrame,
        time_index_name: str | None = None,
        records: Sequence[Any] | None = None,
        *,
        remote_dtypes: bool = True,
        allow_naive_datetime: bool = False,
    ):
        record_column_dtypes_map = record_definitions_to_column_dtypes_map(
            records,
            remote=remote_dtypes,
            allow_naive_datetime=allow_naive_datetime,
        )
        if time_index_name is None:
            time_index_name = data_frame.index.names[0]
            if time_index_name is None:
                time_index_name = "time_index"
                names = [
                    c if i != 0 else time_index_name for i, c in enumerate(data_frame.index.names)
                ]
                data_frame.index.names = names

        time_col_loc = data_frame.index.names.index(time_index_name)
        index_names = data_frame.index.names
        data_frame = data_frame.reset_index()
        data_frame.columns = [str(c) for c in data_frame.columns]
        data_frame = data_frame.rename(columns={data_frame.columns[time_col_loc]: time_index_name})
        column_dtypes_map = pandas_dtypes_to_column_map(
            data_frame.dtypes.to_dict(),
            remote=remote_dtypes,
            allow_naive_datetime=allow_naive_datetime,
        )
        missing_record_columns = [
            column_name
            for column_name in record_column_dtypes_map
            if column_name not in data_frame.columns
        ]
        if missing_record_columns:
            raise ValueError(
                "TimeIndexTableUpdater records declare columns not present in the DataFrame: "
                f"{missing_record_columns}"
            )
        column_dtypes_map.update(record_column_dtypes_map)

        data_frame = data_frame.replace({np.nan: None})

        return data_frame, index_names, column_dtypes_map, time_index_name

    def upsert_data_into_table(
        self,
        data: pd.DataFrame,
        data_source: DataSource,
        overwrite: bool,
        records: Sequence[Any] | None = None,
    ):
        overwrite = True  # ALWAYS OVERWRITE
        if isinstance(self.output_table, str | UUID):
            raise ValueError(
                "TimeIndexTableUpdater writes require output_table to be a bound "
                "TimeIndexMetaTable, not a UID reference."
            )
        if not hasattr(self.output_table, "_require_time_indexed_table_contract"):
            raise ValueError(
                "TimeIndexTableUpdater writes require output_table to expose a complete "
                "TimeIndexMetaTable contract."
            )
        schema_time_index_name, schema_index_names, schema_column_dtypes_map = (
            self.output_table._require_time_indexed_table_contract()
        )


        schema_time_index_name = str(schema_time_index_name)
        schema_index_names = [str(name) for name in schema_index_names]
        data, index_names, column_dtypes_map, time_index_name = self._break_pandas_dataframe(
            data,
            time_index_name=schema_time_index_name,
            records=records,
            remote_dtypes=True,
            allow_naive_datetime=False,
        )
        inferred_index_names = list(index_names)
        index_names = list(schema_index_names)
        if index_names != inferred_index_names:
            raise ValueError(
                "DataFrame index names do not match declared source table "
                f"index_names. DataFrame: {inferred_index_names}; "
                f"declared: {index_names}"
            )
        column_contracts = _column_contracts_from_dtype_map(
            schema_column_dtypes_map,
            index_names=index_names,
            remote=True,
            allow_naive_datetime=False,
        )
        column_dtypes_map = _column_dtype_map_from_contracts(
            column_contracts,
            remote=True,
            allow_naive_datetime=False,
        )
        index_names = list(index_names)
        missing_index_dtypes = [name for name in index_names if name not in column_dtypes_map]
        if missing_index_dtypes:
            raise ValueError(
                "Every index column must exist in the TimeIndexMetaTable column contract. "
                f"Missing: {missing_index_dtypes}"
            )

        # overwrite data origina data frame to release memory
        if not data[time_index_name].is_monotonic_increasing:
            data = data.sort_values(time_index_name)

        duplicates_exist = data.duplicated(subset=index_names).any()
        if duplicates_exist:
            raise Exception(f"Duplicates found in columns: {index_names}")

        index_stats, grouped_dates = get_index_progress_chunk_stats(
            chunk_df=data, index_names=index_names, time_index_name=time_index_name
        )
        index_min_max_stats = combine_index_min_max_stats(
            index_min=index_stats["index_min"],
            index_progress=index_stats["index_progress"],
        )
        multi_index_column_stats = {}
        column_names = [c for c in data.columns if c not in index_names]
        for c in column_names:
            multi_index_column_stats[c] = index_min_max_stats
        answered = []
        data_source.insert_data_into_table(
            serialized_data_frame=data,
            table_update=self,
            overwrite=overwrite,
            time_index_name=time_index_name,
            index_names=index_names,
            grouped_dates=grouped_dates,
            column_dtypes_map=column_dtypes_map,
            update_statistics=compressed_update_statistics(
                global_index_progress=index_stats["_GLOBAL_"],
                index_progress=index_stats["index_progress"],
                index_min=index_stats["index_min"],
                multi_index_column_stats=multi_index_column_stats,
            ),
            on_statistics=answered.append,
        )
        # The last chunk merged this progress and answered the table's statistics
        # (MetaTables #154); a replayed receipt answers none.
        return update_statistics_from_payload(answered[-1]) if answered else None


class BaseUpdateDetails:
    active_update: bool = Field(default=False, description="Flag to indicate if update is active")
    update_pid: int = Field(default=0, description="Process ID of the update")
    error_on_last_update: bool = Field(
        default=False, description="Flag to indicate if there was an error in the last update"
    )
    last_update: datetime.datetime | None = Field(None, description="Timestamp of the last update")
    update_statistics: dict[str, Any] | None = Field(
        None, description="JSON field for update statistics"
    )
    active_update_status: str = Field(
        default="Q", max_length=20, description="Current update status"
    )
    update_priority: int = Field(default=0, description="Priority level of the update")
    last_updated_by_user_uid: str | None = Field(
        None, description="UID reference to the user that last updated this record"
    )


class TimeIndexTableUpdateDetails(BaseUpdateDetails, BasePydanticModel, _MetaTablesBaseObjectOrm):
    ROOT_URL: ClassVar[str | None] = None
    table_update_uid: str | None = Field(
        None, description="Public uid of the related TimeIndexTableUpdate"
    )

    @classmethod
    @pin_api_endpoint
    def patch_for_table_update_uid(
        cls,
        table_update_uid: str,
        *,
        timeout: int | None = None,
        **kwargs,
    ) -> TimeIndexTableUpdateDetails:
        if table_update_uid in (None, ""):
            raise ValueError("TimeIndexTableUpdate uid is required to patch update details.")

        payload = {"json": serialize_to_json(kwargs)}
        r = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="PATCH",
            url=f"{cls.get_object_url()}/{table_update_uid}/",
            payload=payload,
            time_out=timeout,
        )
        if r.status_code != 200:
            raise_for_response(r, payload=payload)
        return cls(**r.json())

    @staticmethod
    def _parse_parameters_filter(parameters):
        for key, value in parameters.items():
            if "__in" in key:
                assert isinstance(value, list)
                parameters[key] = ",".join(value)
        return parameters


class TableMetaData(BaseModel):
    identifier: str | None = Field(
        default=None,
        description=(
            "Optional logical MetaTable identifier. Non-empty values are "
            "unique per catalog."
        ),
    )
    description: str | None = None



class TableSearchHit(BaseModel):
    """One ranked table; ``matched_columns`` are the columns whose name or logical name matched."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    table: MetaTable
    score: float
    matched_columns: list[str] = Field(default_factory=list)


class TableSearchResult(BaseModel):
    """Hits in rank order; ``semantic`` is false while ranking used keywords only."""

    q: str
    semantic: bool
    hits: list[TableSearchHit] = Field(default_factory=list)


class TimeIndexMetaTable(MetaTable):
    ENDPOINT: ClassVar[str] = "time-index-meta-tables"
    COLLECTION_CREATE_ROW_MODEL: ClassVar[type[ManagedTimeIndexMetaTableCollectionCreateRow]] = (
        ManagedTimeIndexMetaTableCollectionCreateRow
    )
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {
        "identifier": ["in", "exact", "contains"],
        "uid": ["in", "exact"],
        "data_source__uid": ["in", "exact"],
        "namespace": ["exact", "contains", "in", "isnull"],
        "physical_schema": ["exact", "in"],
        "physical_table_name": ["exact", "contains", "in"],
        "labels": ["exact", "in", "contains"],
    }
    FILTER_VALUE_NORMALIZERS: ClassVar[dict[str, str]] = {
        "uid": "uid",
        "uid__in": "uid",
        "data_source__uid": "uid",
        "data_source__uid__in": "uid",
        "physical_schema": "str",
        "physical_schema__in": "str",
        "labels": "str",
        "labels__in": "str",
        "labels__contains": "str",
    }
    build_configuration_json_schema: dict[str, Any] | None = Field(
        None,
        description="JSON schema describing the TimeIndexTableUpdater update build configuration.",
    )
    source_class_name: str | None = None
    cadence: str | None = Field(
        None,
        max_length=32,
        description="Optional declared cadence for the time-indexed table.",
    )
    time_indexed_profile: TimeIndexedProfile | None = None
    table_index_names: dict | None = None

    # TS specifi
    compression_policy_config: dict | None = None
    retention_policy_config: dict | None = None

    _drop_indices: bool = False  # for direct incertion we can pass this values
    _rebuild_indices: bool = False  # for direct incertion we can pass this values

    @field_validator("cadence")
    @classmethod
    def _normalize_cadence(cls, value: str | None) -> str | None:
        return _normalize_time_indexed_cadence(value)

    @model_validator(mode="after")
    def _validate_time_indexed_profile_identity(self) -> TimeIndexMetaTable:
        profile = self.time_indexed_profile
        if (
            self.uid is not None
            and profile is not None
            and profile.time_index_meta_table_uid is not None
            and str(profile.time_index_meta_table_uid) != str(self.uid)
        ):
            raise ValueError(
                "time_indexed_profile.time_index_meta_table_uid must match TimeIndexMetaTable.uid."
            )
        return self

    def _time_indexed_storage_layout(self) -> dict[str, Any]:
        profile = self.time_indexed_profile
        if profile is not None and isinstance(profile.storage_layout, Mapping):
            return dict(profile.storage_layout)
        return {}

    @property
    def time_index_name(self) -> str | None:
        profile = self.time_indexed_profile
        if profile is not None and profile.time_index_name:
            return str(profile.time_index_name)
        return None

    @property
    def index_names(self) -> list[str]:
        profile = self.time_indexed_profile
        if profile is not None and profile.index_names:
            return [str(name) for name in profile.index_names]
        return []

    @property
    def column_dtypes_map(self) -> dict[str, str]:
        profile = self.time_indexed_profile
        if profile is not None and profile.column_dtypes_map:
            return normalize_column_dtypes_map(
                profile.column_dtypes_map,
                remote=False,
                allow_naive_datetime=True,
            )

        if self.columns:
            return _column_dtype_map_from_contracts(
                self.columns,
                remote=False,
                allow_naive_datetime=True,
            )

        contract_columns = (
            self.table_contract.get("columns") if isinstance(self.table_contract, Mapping) else None
        )
        if isinstance(contract_columns, Sequence) and not isinstance(
            contract_columns, (str, bytes, bytearray)
        ):
            return _column_dtype_map_from_contracts(
                contract_columns,
                remote=False,
                allow_naive_datetime=True,
            )
        return {}

    def _require_time_indexed_table_contract(self) -> tuple[str, list[str], dict[str, str]]:
        profile = self.time_indexed_profile
        if profile is None:
            raise ValueError(
                "TimeIndexMetaTable contract is incomplete: expected registered "
                "storage profile with time_index_name and index_names, got no "
                "time_indexed_profile."
            )

        time_index_name = profile.time_index_name
        index_names = [str(name) for name in profile.index_names]
        if not time_index_name or not index_names:
            raise ValueError(
                "TimeIndexMetaTable contract is incomplete: expected index_names "
                "from registered storage profile."
            )

        column_dtypes_map = normalize_column_dtypes_map(
            profile.column_dtypes_map,
            remote=False,
            allow_naive_datetime=True,
        )
        if not column_dtypes_map:
            raise ValueError(
                "TimeIndexMetaTable is missing its time-indexed table contract. "
                "Expected column_dtypes_map from registered storage profile."
            )
        return str(time_index_name), index_names, column_dtypes_map

    @staticmethod
    def _date_for_payload(value: Any) -> Any:
        if isinstance(value, datetime.datetime):
            return int(value.timestamp())
        return value

    @classmethod
    def _normalize_dimension_range_map(
        cls,
        dimension_range_map: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]] | None:
        if dimension_range_map is None:
            return None

        normalized = copy.deepcopy(dimension_range_map)
        for descriptor in normalized:
            for key in ("start_date", "end_date"):
                if key in descriptor:
                    descriptor[key] = cls._date_for_payload(descriptor[key])
        return normalized

    def _identity_dimensions_from_time_indexed_profile(self) -> list[str]:
        profile = self.time_indexed_profile
        if profile is None:
            raise ValueError(
                "Cannot validate dimension_range_map because TimeIndexMetaTable "
                "is missing time_indexed_profile."
            )

        time_index_name = str(profile.time_index_name)
        index_names = [str(name) for name in profile.index_names]
        if not time_index_name or not index_names:
            raise ValueError(
                "Cannot validate dimension_range_map because TimeIndexMetaTable "
                "time_indexed_profile is missing time_index_name or index_names."
            )
        return [name for name in index_names if name != time_index_name]

    def _validate_dimension_range_map_coordinates(
        self,
        dimension_range_map: list[dict[str, Any]] | None,
    ) -> None:
        if not dimension_range_map:
            return

        expected_dimensions = self._identity_dimensions_from_time_indexed_profile()
        if not expected_dimensions:
            return

        for position, descriptor in enumerate(dimension_range_map):
            coordinate = descriptor.get("coordinate") if isinstance(descriptor, Mapping) else None
            provided_dimensions = (
                [str(name) for name in coordinate.keys()] if isinstance(coordinate, Mapping) else []
            )
            provided_set = set(provided_dimensions)
            missing_dimensions = [
                dimension for dimension in expected_dimensions if dimension not in provided_set
            ]
            if missing_dimensions:
                raise ValueError(
                    "dimension_range_map coordinate is incomplete for "
                    "TimeIndexMetaTable read. "
                    f"Entry {position} expected identity dimensions "
                    f"{expected_dimensions!r}; provided {provided_dimensions!r}; "
                    f"missing {missing_dimensions!r}."
                )

    def _build_dimension_payload(
        self,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if dimension_filters is not None:
            payload["dimension_filters"] = dimension_filters
        if index_coordinates is not None:
            payload["index_coordinates"] = index_coordinates
        if dimension_range_map is not None:
            self._validate_dimension_range_map_coordinates(dimension_range_map)
            payload["dimension_range_map"] = self._normalize_dimension_range_map(
                dimension_range_map
            )
        return payload

    @classmethod
    @pin_api_endpoint
    def get_or_create(cls, **kwargs):
        kwargs = _with_current_metatable_code_repository_context(kwargs)
        url = cls.get_object_url() + "/get-or-create/"
        payload = {"json": serialize_to_json(kwargs)}
        s = cls.build_session()
        r = make_request(s=s, loaders=cls.LOADERS, r_type="POST", url=url, payload=payload)
        if r.status_code not in [201, 200]:
            raise_for_response(r, payload=payload)

        data = r.json()
        return cls(**data)

    @classmethod
    @pin_api_endpoint
    def register(
        cls,
        request: TimeIndexMetaTableRegistrationRequest | Mapping[str, Any] | None = None,
        *,
        timeout: int | float | tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> TimeIndexMetaTable:
        if request is not None and kwargs:
            raise ValueError("Pass either request or keyword fields, not both.")
        unvalidated_payload = _payload_json(request) if request is not None else dict(kwargs)
        if "code_repository_context" in unvalidated_payload:
            raise ValueError(
                "code_repository_context is SDK-controlled and cannot be supplied by the caller."
            )
        payload = TimeIndexMetaTableRegistrationRequest.model_validate(unvalidated_payload)
        payload_json = _with_current_metatable_code_repository_context(payload)
        request_payload = {"json": serialize_to_json(payload_json)}
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=f"{cls.get_object_url()}/register/",
            payload=request_payload,
            time_out=timeout,
        )
        if response.status_code not in (200, 201):
            raise_for_response(response, payload=request_payload)
        return cls(**response.json())

    @pin_api_endpoint
    def get_data_updates(self, *, timeout: int | None = None) -> UpdateStatistics:
        """Fetch update-progress statistics for this TimeIndexMetaTable table."""
        if self.uid is None:
            raise ValueError("TimeIndexMetaTable must have a uid before fetching update stats.")

        cls = type(self)
        url = f"{cls.get_object_url()}/{self._public_uid()}/get-stats/"
        response = make_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="GET",
            url=url,
            time_out=timeout,
        )
        raise_for_response(response)
        return update_statistics_from_payload(response.json())

    @pin_api_endpoint
    def delete_after_date(
        self,
        after_date: str | datetime.datetime,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """
        Delete rows at or after a cutoff timestamp from this TimeIndexMetaTable table.

        This is a backend tail-delete operation:

        - it hits the TimeIndexMetaTable backend delete-after-date route
        - `after_date` is the inclusive cutoff
        - there is no `end_date`; this is not arbitrary range deletion
        - for multi-index tables, pass `dimension_filters` or
          `index_coordinates` to scope the tail delete

        The authenticated user must have edit access to this TimeIndexMetaTable.

        The returned payload contains the authoritative post-delete table stats,
        including `deleted_count`, `table_empty`, and index metadata. Consumers
        can use those stats to update visible table metadata or refetch the table
        detail after the delete.
        """
        if self.uid is None:
            raise ValueError(
                "TimeIndexMetaTable must have a uid before deleting rows after a date."
            )

        payload_body: dict[str, Any] = {
            "after_date": after_date.isoformat()
            if isinstance(after_date, datetime.datetime)
            else after_date
        }
        payload_body.update(
            self._build_dimension_payload(
                dimension_filters=dimension_filters,
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
        )

        cls = type(self)
        url = f"{cls.get_object_url()}/{self._public_uid()}/delete-after-date/"
        r = data_request(
            s=cls.build_session(),
            loaders=cls.LOADERS,
            r_type="POST",
            url=url,
            payload={"json": payload_body},
            time_out=timeout,
        )
        raise_for_response(r, payload=payload_body)
        return r.json()

    @pin_api_endpoint
    def get_timescale_policies(self, *, timeout: int | None = None) -> dict[str, Any]:
        """
        Read this table's TimescaleDB compression and retention policies.

        The result contains `eligibility`, both policies, the derived compression
        settings, compression stats and the status of the table's Timescale jobs.
        Only tables on a TimescaleDB DataSource have policies.
        """
        url = f"{MetaTable.get_object_url()}/{self._public_uid()}/timescale-policies/"
        cls = type(self)
        r = data_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="GET", url=url, time_out=timeout,
            retry_safe=True,
        )
        raise_for_response(r)
        return r.json()

    @pin_api_endpoint
    def set_timescale_policies(
        self,
        *,
        compression: Mapping[str, Any] | None = None,
        retention: Mapping[str, Any] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """
        Replace this table's TimescaleDB compression and retention policies.

        Each policy is a mapping such as `{"after": "30 days"}` with optional
        `schedule_interval`, `initial_start` and `timezone`. `None` removes the
        policy. Retention permanently drops chunks older than its `after` on every
        run. Requires Writer access; returns the same payload as
        `get_timescale_policies()`. The request replaces the whole state, so it is
        safe to retry.
        """
        def policy(value: Mapping[str, Any] | None) -> dict[str, Any]:
            body = dict(value or {"after": None})
            start = body.get("initial_start")
            if isinstance(start, datetime.datetime):
                body["initial_start"] = start.isoformat()
            return body

        payload_body = {"compression": policy(compression), "retention": policy(retention)}
        url = f"{MetaTable.get_object_url()}/{self._public_uid()}/timescale-policies/"
        cls = type(self)
        r = data_request(
            s=cls.build_session(), loaders=cls.LOADERS, r_type="PUT", url=url,
            payload={"json": payload_body}, time_out=timeout, retry_safe=True,
        )
        raise_for_response(r, payload=payload_body)
        return r.json()

    def delete_table(self):

        self.delete()

    @staticmethod
    def map_columns_to_df(
        df,
        column_dtypes_map: dict,
        time_index_name: str,
        index_names: list[str],
    ) -> pd.DataFrame:
        columns_to_loop = column_dtypes_map.keys()
        for c, c_type in column_dtypes_map.items():
            if c not in columns_to_loop:
                continue
            if c in df.columns:
                df[c] = token_to_pandas_series(
                    df[c],
                    c_type,
                    is_time_index=c == time_index_name,
                )
        df = df.set_index(index_names)
        return df

    @pin_api_endpoint
    def get_last_observation(
        self,
        *,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        timeout=None,
    ):
        base_url = self.get_object_url()
        payload = {
            "json": self._build_dimension_payload(
                dimension_filters=dimension_filters,
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
        }
        s = self.build_session()
        url = f"{base_url}/{self._public_uid()}/get-last-observation/"
        r = data_request(retry_safe=True,
            r_type="POST",
            url=url,
            payload=payload,
            s=s,
            loaders=self.LOADERS,
            time_out=timeout,
        )
        if r.status_code != 200:
            raise Exception(f"Error in request {r.text}")
        df = pd.DataFrame(r.json())
        if df.empty:
            return df
        time_index_name, index_names, column_dtypes_map = (
            self._require_time_indexed_table_contract()
        )
        try:
            df[time_index_name] = pd.to_datetime(df[time_index_name], format="ISO8601")
        except Exception as e:
            raise e

        df = self.map_columns_to_df(
            df=df,
            column_dtypes_map=column_dtypes_map,
            time_index_name=time_index_name,
            index_names=index_names,
        )

        from .encryption import decrypt_frame
        return decrypt_frame(df, table=self)

    @classmethod
    @pin_api_endpoint
    def _iter_date_pages(
        cls, url, start_date=None, end_date=None, great_or_equal=None, less_or_equal=None,
        dimension_filters=None, index_coordinates=None, dimension_range_map=None,
        columns=None, table_update_uid=None, *, page_size=500, max_rows=None,
        max_bytes=None, deadline_seconds=None,
    ):
        from .transfer import DEFAULT_LIMITS, CollectionBudget
        if not 1 <= page_size <= DEFAULT_LIMITS.max_page_rows:
            raise ValueError("page_size must be between 1 and 10000")
        budget = CollectionBudget(max_rows, max_bytes, deadline_seconds)
        session = cls.build_session()
        ranges = (dimension_range_map[n:n + 100] for n in range(0, len(dimension_range_map), 100)) if dimension_range_map else (None,)
        for selection in ranges:
            offset = 0
            while True:
                budget.check()
                body = dict(start_date=start_date.timestamp() if start_date else None,
                            end_date=end_date.timestamp() if end_date else None,
                            great_or_equal=great_or_equal, less_or_equal=less_or_equal,
                            columns=columns, limit=page_size, offset=offset)
                for key, value in (("dimension_filters", dimension_filters),
                                   ("index_coordinates", index_coordinates),
                                   ("dimension_range_map", selection),
                                   ("table_update_uid", table_update_uid)):
                    if value is not None:
                        body[key] = str(value) if key == "table_update_uid" else value
                with budget.window():
                    response = data_request(s=session, loaders=cls.LOADERS, r_type="POST",
                                            url=url, payload={"json": body}, retry_safe=True)
                if response.status_code != 200:
                    raise_for_response(response)
                page = response.json()
                rows = page.get("results", [])
                budget.add(rows)
                next_offset = page.get("next_offset")
                if next_offset is not None and (not rows or next_offset <= offset):
                    raise ValueError("Server returned a non-progressing page.")
                yield rows, page.get("output_table")
                if next_offset is None:
                    break
                offset = next_offset

    @classmethod
    @pin_api_endpoint
    def _get_data_between_dates_common(cls, url, start_date=None, end_date=None,
        great_or_equal=None, less_or_equal=None, dimension_filters=None,
        index_coordinates=None, dimension_range_map=None, columns=None,
        table_update_uid=None, *, page_size=500, max_rows=None, max_bytes=None,
        deadline_seconds=None):
        """Collect a complete result within explicit row, byte and elapsed budgets."""
        rows, output = [], None
        for batch, metadata in cls._iter_date_pages(url, start_date, end_date,
            great_or_equal, less_or_equal, dimension_filters, index_coordinates,
            dimension_range_map, columns, table_update_uid, page_size=page_size,
            max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds):
            rows.extend(batch)
            output = metadata or output
        frame = pd.DataFrame(rows)
        return (frame, cls(**output) if output else None) if table_update_uid is not None else frame

    @pin_api_endpoint
    def iter_batches(self, *, start_date=None, end_date=None, great_or_equal=None,
                     less_or_equal=None, dimension_filters=None, index_coordinates=None,
                     dimension_range_map=None, columns=None, page_size=500,
                     max_rows=None, max_bytes=None, deadline_seconds=None):
        """Yield typed time-index frames; close the iterator or break to stop reads.

        Pages are offset-based and do not provide a cross-request snapshot.
        There is no prefetch; at most one page is retained by this iterator.
        """
        url = self.get_object_url() + f"/{self._public_uid()}/get-data-between-dates-from-remote/"
        dimensions = self._build_dimension_payload(dimension_filters=dimension_filters,
            index_coordinates=index_coordinates, dimension_range_map=dimension_range_map)
        time_name, index_names, dtypes = self._require_time_indexed_table_contract()
        for rows, _ in self._iter_date_pages(url, start_date, end_date, great_or_equal,
            less_or_equal, columns=columns, page_size=page_size, max_rows=max_rows,
            max_bytes=max_bytes, deadline_seconds=deadline_seconds, **dimensions):
            if rows:
                from .encryption import decrypt_frame
                yield decrypt_frame(self.map_columns_to_df(df=pd.DataFrame(rows), column_dtypes_map=dtypes,
                                                           time_index_name=time_name, index_names=index_names),
                                    table=self)

    def get_data_between_dates_from_api(
        self,
        start_date: datetime.datetime = None,
        end_date: datetime.datetime = None,
        great_or_equal: bool = None,
        less_or_equal: bool = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        columns: list = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ):
        """Read remote rows through the canonical detail action.

        Columns encrypted in the application process (ADR 0025) are decrypted when
        this process can read their Secret; ``frame.attrs["undecrypted_columns"]``
        names the rest.
        """
        url = self.get_object_url() + f"/{self._public_uid()}/get-data-between-dates-from-remote/"
        dimension_payload = self._build_dimension_payload(
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
        )

        frame = self._get_data_between_dates_common(
            url=url,
            page_size=page_size, max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds,
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_payload.get("dimension_filters"),
            index_coordinates=dimension_payload.get("index_coordinates"),
            dimension_range_map=dimension_payload.get("dimension_range_map"),
            columns=columns,
            table_update_uid=None,
        )
        from .encryption import decrypt_frame
        return decrypt_frame(frame, table=self)

    @classmethod
    def get_data_between_dates_from_table_update(
        cls,
        table_update_uid: str,
        start_date: datetime.datetime = None,
        end_date: datetime.datetime = None,
        great_or_equal: bool = None,
        less_or_equal: bool = None,
        dimension_filters: dict[str, list[Any]] | None = None,
        index_coordinates: list[dict[str, Any]] | None = None,
        dimension_range_map: list[dict[str, Any]] | None = None,
        columns: list = None,
        *, page_size: int = 500, max_rows: int | None = None,
        max_bytes: int | None = None, deadline_seconds: float | None = None,
    ) -> tuple[pd.DataFrame, TimeIndexMetaTable | None]:
        """
        Fetch rows from the output table of one canonical table-update UID.
        """
        if table_update_uid in (None, ""):
            raise ValueError(
                "get_data_between_dates_from_table_update requires a TimeIndexTableUpdate uid."
            )
        url = cls.get_object_url() + "/get-data-between-dates-from-table-update/"
        dimension_range_map = cls._normalize_dimension_range_map(dimension_range_map)

        frame, table = cls._get_data_between_dates_common(
            url=url,
            page_size=page_size, max_rows=max_rows, max_bytes=max_bytes, deadline_seconds=deadline_seconds,
            start_date=start_date,
            end_date=end_date,
            great_or_equal=great_or_equal,
            less_or_equal=less_or_equal,
            dimension_filters=dimension_filters,
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
            columns=columns,
            table_update_uid=table_update_uid,
        )
        if table is not None:
            from .encryption import decrypt_frame
            frame = decrypt_frame(frame, table=table)
        return frame, table


class BaseUpdateStatistics(BaseModel):
    """
    Backend-agnostic update-state envelope shared by updater types.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)


class UpdateStatistics(BaseUpdateStatistics):
    """
    Time-index-table progress statistics used by ``TimeIndexTableUpdater``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    global_index_progress: dict[str, datetime.datetime | None] | None = None
    index_progress: dict[str, Any] | None = None
    index_min: dict[str, Any] | None = None

    max_time_index_value: datetime.datetime | None = (
        None  # does not include filter applicable for 1d index
    )
    limit_update_time: datetime.datetime | None = None  # Optional updater time limit.

    _max_time_in_update_statistics: datetime.datetime | None = None  # include filter
    _initial_fallback_date: datetime.datetime | None = None

    multi_index_column_stats: dict[str, Any] | None = None
    is_backfill: bool = False

    @staticmethod
    def _to_utc_datetime(value: Any):
        # pandas / numpy friendly path first
        if hasattr(value, "to_pydatetime"):  # pandas.Timestamp
            value = value.to_pydatetime()
        # Handle numpy.datetime64 without importing numpy explicitly
        if type(value).__name__ == "datetime64":
            try:
                import pandas as pd  # only if available

                value = pd.to_datetime(value).to_pydatetime()
            except Exception:
                return value

        if isinstance(value, datetime.datetime):
            return (
                value.astimezone(datetime.UTC)
                if value.tzinfo
                else value.replace(tzinfo=datetime.UTC)
            )

        if isinstance(value, (int | float)):
            v = float(value)
            # seconds / ms / µs / ns heuristics by magnitude
            if v > 1e17:  # ns
                v /= 1e9
            elif v > 1e14:  # µs
                v /= 1e6
            elif v > 1e11:  # ms
                v /= 1e3
            return datetime.datetime.fromtimestamp(v, tz=datetime.UTC)

        if isinstance(value, str):
            s = value.strip()
            if s.endswith("Z"):  # ISO Z suffix
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.datetime.fromisoformat(s)
                return dt.astimezone(datetime.UTC) if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)
            except ValueError:
                return value

        return value

    @classmethod
    def _normalize_nested(cls, obj: Any):
        if obj is None:
            return None
        if isinstance(obj, dict):
            return {k: cls._normalize_nested(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [cls._normalize_nested(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(cls._normalize_nested(v) for v in obj)
        return cls._to_utc_datetime(obj)

    @field_validator(
        "global_index_progress",
        "multi_index_column_stats",
        mode="before",
    )
    @classmethod
    def _coerce_nested_timestamp_fields(cls, v):
        # Normalize before standard parsing so ints/strings become datetimes
        return cls._normalize_nested(v)

    @field_validator("index_progress", "index_min", mode="before")
    @classmethod
    def _coerce_identity_progress(cls, v):
        # Keep identity keys in the string form the API stores, so a UUID, int or
        # str lookup finds the same entry.
        return _normalize_update_stat_mapping_keys(cls._normalize_nested(v))

    @field_validator("max_time_index_value", mode="before")
    @classmethod
    def _coerce_max_time_index_value(cls, v):
        return cls._to_utc_datetime(v)

    def model_post_init(self, __context: Any) -> None:
        if self.global_index_progress is not None:
            global_max = self.global_index_progress.get("max")
            if global_max is not None:
                self.max_time_index_value = global_max

        if self._max_time_in_update_statistics is None:
            self._max_time_in_update_statistics = self.max_time_index_value

    def _progress_stats(self) -> dict[str, Any]:
        return self.index_progress or {}

    def _set_progress_stats(self, stats: dict[str, Any] | None) -> None:
        self.index_progress = _normalize_update_stat_mapping_keys(self._normalize_nested(stats))

    @classmethod
    def return_empty(cls):
        return cls()

    def pretty_print(self):
        print(f"{self.__class__.__name__} summary:")

        # DataFrame
        observation = getattr(self, "last_observation", None)
        if observation is None or observation.empty:
            print("  last_observation: empty DataFrame")
        else:
            rows, cols = observation.shape
            print(f"  last_observation: DataFrame with {rows} rows × {cols} columns")

        # Other attributes
        print(f"  max_time_index_value: {self.max_time_index_value}")
        print(f"  _max_time_in_update_statistics: {self._max_time_in_update_statistics}")

    def identity_values(self):
        return list(self._progress_stats().keys())

    def get_max_time_in_update_statistics(self):
        if not hasattr(self, "_max_time_in_update_statistics"):
            self._max_time_in_update_statistics = (
                self.max_time_index_value or self._initial_fallback_date
            )
        if self._max_time_in_update_statistics is None and self.index_progress is not None:
            values = self.get_index_progress_leaf_values()
            self._max_time_in_update_statistics = max(values) if values else None

        return self._max_time_in_update_statistics

    @property
    def is_any_identity_on_fallback_date(self) -> bool:
        """Return true if any index progress leaf equals _initial_fallback_date."""
        return any(
            value == self._initial_fallback_date for value in self.get_index_progress_leaf_values()
        )

    @property
    def are_all_identities_on_fallback_date(self) -> bool:
        """Return true if all index progress leaves equal _initial_fallback_date."""
        return all(
            value == self._initial_fallback_date for value in self.get_index_progress_leaf_values()
        )

    def get_columnar_identity_range_map_great_or_equal(
        self,
        extra_time_delta: datetime.timedelta | None = None,
        column_filter: list[str] | None = None,
    ):
        multi_index_column_stats = self.multi_index_column_stats or {}
        if column_filter is None:
            column_filter = list(multi_index_column_stats.keys())
        column_stats_by_column = {
            column_name: copy.deepcopy(multi_index_column_stats.get(column_name, {}))
            for column_name in column_filter
        }

        def _start_dt(bounds):
            dt = (
                (bounds or {}).get("max") if isinstance(bounds, dict) else bounds
            ) or self._initial_fallback_date
            if extra_time_delta:
                dt = dt + extra_time_delta
            return dt

        range_map = {
            col: {
                identity_value: DateInfo(
                    {
                        "start_date_operand": ">=",
                        "start_date": _start_dt(bounds),
                    }
                )
                for identity_value, bounds in col_stats.items()
            }
            for col, col_stats in column_stats_by_column.items()
            if col in column_filter
        }

        return range_map

    def get_identity_range_map_great_or_equal(
        self,
        extra_time_delta: datetime.timedelta | None = None,
    ):
        if extra_time_delta is None:
            range_map = {
                k: DateInfo(
                    {"start_date_operand": ">=", "start_date": v or self._initial_fallback_date}
                )
                for k, v in self._progress_stats().items()
            }
        else:
            range_map = {
                k: DateInfo(
                    {
                        "start_date_operand": ">=",
                        "start_date": (v or self._initial_fallback_date) + extra_time_delta,
                    }
                )
                for k, v in self._progress_stats().items()
            }
        return range_map

    def iter_index_progress_coordinates(
        self,
        *,
        identity_dimensions: Sequence[str],
    ) -> list[tuple[dict[str, Any], Any]]:
        """
        Return `(coordinate, timestamp)` leaves from canonical `index_progress`.

        `identity_dimensions` must match `index_names[1:]` for multidimensional
        stats. Callers must pass it explicitly; UpdateStatistics does not infer
        identity dimension names.
        """
        progress_stats = self._progress_stats()
        if not progress_stats:
            return []

        dimensions = list(identity_dimensions)
        coordinates: list[tuple[dict[str, Any], Any]] = []

        def _visit(node: Any, depth: int, coordinate: dict[str, Any]) -> None:
            if isinstance(node, dict):
                if depth >= len(dimensions):
                    raise ValueError(
                        "identity_dimensions must include a name for every "
                        "nested index_progress level."
                    )
                dimension_name = dimensions[depth]
                for key, value in node.items():
                    _visit(value, depth + 1, {**coordinate, dimension_name: key})
                return

            coordinates.append((coordinate, node))

        _visit(progress_stats, 0, {})
        return coordinates

    def get_index_progress_leaf_values(self) -> list[Any]:
        values: list[Any] = []

        def _visit(node: Any) -> None:
            if isinstance(node, dict):
                for value in node.values():
                    _visit(value)
                return
            if node is not None:
                values.append(node)

        _visit(self._progress_stats())
        return values

    def get_dimension_range_map_great_or_equal(
        self,
        *,
        identity_dimensions: Sequence[str],
        extra_time_delta: datetime.timedelta | None = None,
    ) -> list[dict[str, Any]]:
        dimension_range_map = []
        for coordinate, value in self.iter_index_progress_coordinates(
            identity_dimensions=identity_dimensions
        ):
            start_date = value or self._initial_fallback_date
            if start_date is not None and extra_time_delta is not None:
                start_date = start_date + extra_time_delta
            dimension_range_map.append(
                {
                    "coordinate": coordinate,
                    "start_date_operand": ">=",
                    "start_date": start_date,
                }
            )
        return dimension_range_map

    def get_last_update_for_identity(self, identity_value):
        return self._progress_stats().get(statistics_key(identity_value))

    def get_earliest_update_for_identity(self, identity_value):
        stats = self._progress_stats().get(statistics_key(identity_value))
        if not stats:
            return self._initial_fallback_date

        def _min_in_nested(node):
            # If this is a dict, recurse into its values
            if isinstance(node, dict):
                m = None
                for v in node.values():
                    cand = _min_in_nested(v)
                    if cand is not None and (m is None or cand < m):
                        m = cand
                return m
            # Leaf: assume it’s a timestamp (datetime or numeric)
            return node

        return _min_in_nested(stats)

    def filter_identity_level(
        self,
        level: int,
        filters: list,
    ):
        """
        Prune `self.index_progress` so that at the specified index level
        only the given keys remain.  Works for any depth of nesting.

        Parameters
        ----------
        level_name : str
            The name of the index-level to filter on (must be one of
            self.metadata.time_indexed_profile.index_names).
        filters : List
            The allowed values at that level.  Any branches whose key at
            `level_name` is not in this list will be removed.

        Returns
        -------
        self
            (Allows method chaining.)
        """
        # Determine the numeric depth of the target level
        #   0 == first identity level, 1 == second identity level, etc.
        target_depth = level - 1
        allowed = {statistics_key(value) for value in filters}

        # Special-case: filtering on the first identity level.
        if target_depth == 0:
            self._set_progress_stats(
                {
                    identity_value: stats
                    for identity_value, stats in self._progress_stats().items()
                    if identity_value in allowed
                }
            )
            return self

        default = self._initial_fallback_date

        def _prune(node: Any, current_depth: int) -> Any:
            # leaf timestamp
            if not isinstance(node, dict):
                return node

            # we've reached the level to filter
            if current_depth == target_depth:
                out: dict[str, Any] = {}
                for key in allowed:
                    if key in node:
                        out[key] = node[key]
                    else:
                        # missing filter → assign fallback date
                        out[key] = default
                return out

            # otherwise recurse deeper
            pruned: dict[str, Any] = {}
            for key, subnode in node.items():
                new_sub = _prune(subnode, current_depth + 1)
                # keep non-empty dicts or valid leaves
                if isinstance(new_sub, dict):
                    if new_sub:
                        pruned[key] = new_sub
                elif new_sub is not None:
                    pruned[key] = new_sub
            return pruned

        new_stats: dict[str, Any] = {}
        # stats dict sits at depth=1 under each top-level identity.
        for identity_value, stats in self._progress_stats().items():
            if stats is None:
                new_stats[identity_value] = {f: self._initial_fallback_date for f in allowed}
            else:
                pr = _prune(stats, current_depth=1)
                new_stats[identity_value] = pr or None

        self._set_progress_stats(new_stats)
        return self

    def _get_update_statistics_for_identity_values(
        self,
        identity_values: list | None,
        init_fallback_date=None,
    ):
        new_update_statistics = {}
        progress_stats = self.index_progress
        if identity_values is None:
            identity_values = list((progress_stats or {}).keys())

        for identity_value in identity_values:
            key = statistics_key(identity_value)
            if progress_stats and key in progress_stats:
                new_update_statistics[key] = progress_stats[key]
            else:
                new_update_statistics[key] = init_fallback_date

        def _max_in_nested(d):
            """
            Recursively find the max leaf value in a nested dict-of-dicts,
            where the leaves are comparable (e.g. datetime objects).
            Returns None if there are no leaves.
            """
            max_val = None
            for v in d.values():
                if isinstance(v, dict):
                    candidate = _max_in_nested(v)
                else:
                    candidate = v
                if candidate is not None and (max_val is None or candidate > max_val):
                    max_val = candidate
            return max_val

        _max_time_in_identity_statistics = (
            _max_in_nested(new_update_statistics)
            if len(new_update_statistics) > 0
            else init_fallback_date
        )

        return new_update_statistics, _max_time_in_identity_statistics

    def update_identity_scope(
        self,
        identity_values: list | None,
        *,
        init_fallback_date: datetime = None,
    ):
        new_update_statistics = self.index_progress

        if identity_values is not None:
            new_update_statistics, _max_time_in_identity_statistics = (
                self._get_update_statistics_for_identity_values(
                    identity_values=identity_values,
                    init_fallback_date=init_fallback_date,
                )
            )

        else:
            _max_time_in_identity_statistics = self.max_time_index_value or init_fallback_date

        new_multi_index_column_stats = self.multi_index_column_stats
        if (
            new_update_statistics is not None
            and self.max_time_index_value is not None
            and self.multi_index_column_stats is not None
        ):
            new_multi_index_column_stats = {
                k: v
                for k, v in self.multi_index_column_stats.items()
                if k in new_update_statistics.keys()
            }

        du = UpdateStatistics(
            index_progress=new_update_statistics,
            max_time_index_value=self.max_time_index_value,
            multi_index_column_stats=new_multi_index_column_stats,
        )
        du._max_time_in_update_statistics = _max_time_in_identity_statistics
        du._initial_fallback_date = init_fallback_date
        return du

    def __getitem__(self, key: Any) -> Any:
        if self.index_progress is None:
            raise KeyError(f"{key} not found (index_progress is None).")
        return self.index_progress[statistics_key(key)]

    def __setitem__(self, key: Any, value: Any) -> None:
        progress_stats = dict(self._progress_stats())
        progress_stats[statistics_key(key)] = self._normalize_nested(value)
        self._set_progress_stats(progress_stats)

    def __delitem__(self, key: Any) -> None:
        key = statistics_key(key)
        if not self.index_progress or key not in self.index_progress:
            raise KeyError(f"{key} not found in index_progress.")
        progress_stats = dict(self.index_progress)
        del progress_stats[key]
        self._set_progress_stats(progress_stats)

    def __iter__(self):
        """Iterate over keys."""
        if self.index_progress is None:
            return iter([])
        return iter(self.index_progress)

    def __len__(self) -> int:
        if not self.index_progress:
            return 0
        return len(self.index_progress)

    def keys(self):
        if not self.index_progress:
            return []
        return self.index_progress.keys()

    def values(self):
        if not self.index_progress:
            return []
        return self.index_progress.values()

    def items(self):
        if not self.index_progress:
            return []
        return self.index_progress.items()

    def filter_df_by_latest_value(self, df: pd.DataFrame) -> pd.DataFrame:
        names = list(df.index.names)
        time_level = names[0]
        identity_levels = [n for n in names if n != time_level]

        # Single-index time-index table fallback.
        if not identity_levels:
            if self.max_time_index_value is not None:
                df = df[df.index > self.max_time_index_value]
                return df
            else:
                return df

        # Build a mask by iterating over each row tuple + its timestamp
        mask = []
        progress_stats = self._progress_stats()
        for idx_tuple, ts in zip(df.index, df.index.get_level_values(time_level), strict=False):
            if not isinstance(idx_tuple, tuple):
                idx_tuple = (idx_tuple,)
            # map level names → values
            level_vals = dict(zip(names, idx_tuple, strict=False))

            nested = progress_stats
            for lvl in identity_levels:
                # Stored keys are strings; a UUID or int level value must be compared as one.
                key = statistics_key(level_vals[lvl])
                if not isinstance(nested, dict) or key not in nested:
                    # no prior stats for this subgroup → keep row
                    nested = None
                    break
                nested = nested[key]

            # if we couldn’t find a prior timestamp, or this ts is newer, keep it
            if nested is None or ts > nested:
                mask.append(True)
            else:
                # ts ≤ last seen → filter out
                mask.append(False)

        # apply the mask
        df = df[mask]

        # drop any exact duplicate multi‐index rows that remain
        dup = df.index.duplicated(keep="first")
        if dup.any():
            n = dup.sum()
            logger.warning(f"Removed {n} duplicated rows after filtering.")
            df = df[~dup]
        return df


def _assign_nested_coordinate(root: dict[Any, Any], keys: list[Any], value: Any) -> None:
    if not keys:
        return
    normalized_keys = [statistics_key(key) for key in keys]
    sub = root
    for key in normalized_keys[:-1]:
        existing = sub.setdefault(key, {})
        if not isinstance(existing, dict):
            raise ValueError("Update statistics coordinate keys collide after JSON normalization.")
        sub = existing
    final_key = normalized_keys[-1]
    if final_key in sub:
        raise ValueError("Update statistics coordinate keys collide after JSON normalization.")
    sub[final_key] = value


def _normalize_update_stat_mapping_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = statistics_key(key)
            if normalized_key in normalized:
                raise ValueError(
                    "Update statistics coordinate keys collide after JSON normalization: "
                    f"{normalized_key!r}."
                )
            normalized[normalized_key] = _normalize_update_stat_mapping_keys(item)
        return normalized
    if isinstance(value, list):
        return [_normalize_update_stat_mapping_keys(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_update_stat_mapping_keys(item) for item in value]
    return value


def get_index_progress_chunk_stats(chunk_df, time_index_name, index_names):
    index_names = list(index_names)
    chunk_stats = {
        "_GLOBAL_": {
            "max": UpdateStatistics._to_utc_datetime(chunk_df[time_index_name].max()),
            "min": UpdateStatistics._to_utc_datetime(chunk_df[time_index_name].min()),
        },
        "index_progress": {},
        "index_min": {},
    }
    grouped_dates = None
    if len(index_names) > 1:
        identity_dimensions = index_names[1:]
        grouped_dates = chunk_df.groupby(identity_dimensions)[time_index_name].agg(["min", "max"])
        df = grouped_dates.reset_index()

        for _, row in df.iterrows():
            keys = [row[level] for level in identity_dimensions]
            _assign_nested_coordinate(
                chunk_stats["index_progress"],
                keys,
                UpdateStatistics._to_utc_datetime(row["max"]),
            )
            _assign_nested_coordinate(
                chunk_stats["index_min"],
                keys,
                UpdateStatistics._to_utc_datetime(row["min"]),
            )
    return chunk_stats, grouped_dates


def combine_index_min_max_stats(index_min: dict[str, Any], index_progress: dict[str, Any]):
    if not isinstance(index_progress, dict):
        return {"min": index_min, "max": index_progress}

    combined = {}
    for key, progress_value in index_progress.items():
        min_value = index_min.get(key) if isinstance(index_min, dict) else None
        if isinstance(progress_value, dict):
            combined[key] = combine_index_min_max_stats(min_value or {}, progress_value)
        else:
            combined[key] = {"min": min_value, "max": progress_value}
    return combined


def request_to_datetime(value: Any):
    return UpdateStatistics._to_utc_datetime(value)


class LastUpdateMultiIndexStatsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, arbitrary_types_allowed=True)

    global_stats: dict[str, Any] = Field(..., alias="_GLOBAL_")
    index_progress: dict[str, Any] = Field(default_factory=dict)
    index_min: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_mapping_keys(cls, value: Any) -> Any:
        return _normalize_update_stat_mapping_keys(value)

    def to_payload(self) -> dict[str, Any]:
        return {
            "_GLOBAL_": self.global_stats,
            "index_progress": self.index_progress,
            "index_min": self.index_min,
        }


class LastUpdateIndexTimePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, arbitrary_types_allowed=True)

    global_stats: dict[str, Any] | None = Field(default=None, alias="_GLOBAL_")
    global_index_progress: dict[str, Any] | None = None
    index_progress: dict[str, Any] | None = None
    index_min: dict[str, Any] | None = None
    multi_index_stats: LastUpdateMultiIndexStatsPayload | None = None
    multi_index_column_stats: dict[str, Any] | None = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_mapping_keys(cls, value: Any) -> Any:
        return _normalize_update_stat_mapping_keys(value)

    @model_validator(mode="after")
    def _validate_shape(self):
        top_level_progress_keys = [
            self.global_stats is not None,
            self.global_index_progress is not None,
            self.index_progress is not None,
            self.index_min is not None,
        ]
        has_top_level_shape = any(top_level_progress_keys)
        if self.multi_index_stats is not None and has_top_level_shape:
            raise ValueError("Use either multi_index_stats or top-level progress fields, not both.")

        if self.multi_index_stats is None:
            if self.global_stats is not None and self.global_index_progress is not None:
                raise ValueError("Use either _GLOBAL_ or global_index_progress, not both.")
            if (self.global_stats is None and self.global_index_progress is None) or (
                self.index_progress is None or self.index_min is None
            ):
                raise ValueError(
                    "Top-level payloads require global_index_progress or _GLOBAL_, "
                    "index_progress, and index_min."
                )
        return self

    def to_nested_payload(self) -> dict[str, Any]:
        if self.multi_index_stats is not None:
            multi_index_stats = self.multi_index_stats.to_payload()
        else:
            multi_index_stats = {
                "_GLOBAL_": self.global_index_progress or self.global_stats,
                "index_progress": self.index_progress or {},
                "index_min": self.index_min or {},
            }

        return {
            "multi_index_stats": multi_index_stats,
            "multi_index_column_stats": self.multi_index_column_stats or {},
        }


def update_statistics_from_payload(payload: Mapping[str, Any]) -> UpdateStatistics:
    """``UpdateStatistics`` from a ``get-stats`` answer, as a chunk insert also gives it."""
    if "update_statistics" in payload and isinstance(payload["update_statistics"], Mapping):
        payload = payload["update_statistics"]
    multi_index_stats = payload.get("multi_index_stats") or {}
    return UpdateStatistics(
        global_index_progress=(
            payload.get("global_index_progress")
            or multi_index_stats.get("_GLOBAL_")
            or multi_index_stats.get("global_index_progress")
        ),
        index_progress=payload.get("index_progress") or multi_index_stats.get("index_progress"),
        index_min=payload.get("index_min") or multi_index_stats.get("index_min"),
        multi_index_column_stats=payload.get("multi_index_column_stats"),
    )


def compressed_update_statistics(**statistics: Any) -> str:
    """Statistics as set-last-update-index-time-from-update-stats and a chunk insert take them."""
    data_to_comp = build_last_update_index_time_payload(**statistics)
    chunk_json_str = json.dumps(serialize_to_json(data_to_comp))
    return base64.b64encode(gzip.compress(chunk_json_str.encode("utf-8"))).decode("utf-8")


def build_last_update_index_time_payload(
    *,
    global_index_progress: dict[str, Any] | None = None,
    index_progress: dict[str, Any] | None = None,
    index_min: dict[str, Any] | None = None,
    multi_index_stats: dict[str, Any] | None = None,
    multi_index_column_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if multi_index_stats is not None and any(
        value is not None for value in [global_index_progress, index_progress, index_min]
    ):
        raise ValueError("Use either multi_index_stats or top-level progress fields, not both.")

    raw_payload: dict[str, Any] = {"multi_index_column_stats": multi_index_column_stats or {}}
    if multi_index_stats is not None:
        raw_payload["multi_index_stats"] = multi_index_stats
    else:
        raw_payload.update(
            {
                "global_index_progress": global_index_progress,
                "index_progress": index_progress,
                "index_min": index_min,
            }
        )

    normalized_payload = _normalize_update_stat_mapping_keys(raw_payload)
    return LastUpdateIndexTimePayload.model_validate(normalized_payload).to_nested_payload()




def _resource_logs(resource, query):
    from metatables.log_contract import LogPage
    uid = str(UUID(str(resource.uid)))
    response = make_request(s=resource.build_session(), loaders=resource.LOADERS,
        r_type="GET", url=f"{resource.get_object_url()}/{uid}/logs/",
        payload={"params": {key: value for key, value in query.items() if value is not None}})
    if response.status_code != 200:
        raise_for_response(response)
    return LogPage.model_validate(response.json())

class _TableUpdateRunFields:
    root_run_uid: str | None = None
    graph_availability: str = "unavailable"
    outcome: str | None = None
    log_capture: dict | None = None
    uid: str | None = Field(None, description="Public uid of this table update run")
    update_time_start: datetime.datetime
    update_time_end: datetime.datetime | None = None
    error_on_update: bool = False
    trace_id: str | None = Field(default=None, max_length=255)
    updated_by_user_uid: str | None = Field(
        None, description="UID reference to the user that updated this record"
    )
    # extra fields for local control
    update_statistics: BaseUpdateStatistics | None = None
    upstream_update_uids: list[str] | None = Field(
        None,
        description=(
            "Uids of the update's direct upstream dependencies, as set-start-of-execution "
            "reports them. The backend reads them off the update node's "
            "`upstream_update_dependencies` edges, which the time-index table updater hard "
            "cut renamed from `downstream_direct_dependencies`; this field carries that "
            "canonical name rather than the pre-cut one."
        ),
    )


class TableUpdateRun(_TableUpdateRunFields, BasePydanticModel, _MetaTablesBaseObjectOrm):
    @pin_api_endpoint
    def get_graph(self) -> dict:
        """Read this attempt's saved invocation graph under current table grants."""
        url = f"{self.get_object_url()}/{UUID(str(self.uid))}/graph/"
        response = make_request(s=self.build_session(), loaders=self.LOADERS, r_type="GET", url=url)
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @pin_api_endpoint
    def set_node_state(self, state: str, reason: str | None = None) -> dict:
        """Report calculation start or an explicit skip for an admitted graph node."""
        url = f"{self.get_object_url()}/{UUID(str(self.uid))}/node-state/"
        response = make_request(s=self.build_session(), loaders=self.LOADERS, r_type="PATCH", url=url,
                                payload={"json": {"state": state, "reason": reason}})
        if response.status_code != 200:
            raise_for_response(response)
        return response.json()

    @pin_api_endpoint
    def get_logs(self, *, level=None, event=None, start_time=None, end_time=None, limit=50, cursor=None):
        """Read a bounded page through the connected API's active log adapter."""
        return _resource_logs(self, dict(level=level, event=event, start_time=start_time,
            end_time=end_time, limit=limit, cursor=cursor))

    ROOT_URL: ClassVar[str | None] = None
    table_update_uid: str | None = Field(
        None, description="Public uid of the related TimeIndexTableUpdate"
    )
    last_time_index_value: datetime.datetime | None = None


class UpdateBatchResponse[UpdateT, UpdateDetailsT, TimeIndexedProfileT](BaseModel):
    model_config = ConfigDict(extra="forbid")

    time_indexed_profile_map: dict[str, TimeIndexedProfileT | None]
    state_data: dict[str, UpdateDetailsT]
    all_index_stats: dict[str, Any]
    table_updates: list[UpdateT]


def _with_current_metatable_code_repository_context(payload):
    payload_json = _payload_json(payload)
    if "code_repository_context" in payload_json:
        raise ValueError("Code repository context cannot be supplied by the caller.")
    pinned = _operation_data_source.get()
    if pinned is None:
        from metatables.runtime_context import get_runtime_context
        effective = get_runtime_context().require_data_source_uid()
    else:
        effective = str(pinned.uid)
    selected = payload_json.get("data_source_uid")
    if selected and str(selected) != effective:
        raise ValueError("Requested DataSource differs from the effective API DataSource.")
    return payload_json


def _with_current_metatable_code_repository_context_collection(payloads):
    return [_with_current_metatable_code_repository_context(payload) for payload in payloads]


@dataclass
class PodDataSource:
    """Session view of the API-selected DataSource; contains no storage engine."""
    data_source: DataSource | None = None

    def set_remote_db(self):
        from metatables.runtime_context import get_runtime_context
        return self._select(get_runtime_context())

    def _select(self, context):
        uid = context.require_data_source_uid()
        self.data_source = DataSource(**{**context.data_source, "uid": uid})
        return self.data_source


SessionDataSource = PodDataSource()
# The source one operation selected; the next operation asks the API again.
_operation_data_source: ContextVar[DataSource | None] = ContextVar(
    "metatables_operation_data_source", default=None
)


def get_session_data_source() -> DataSource:
    pinned = _operation_data_source.get()
    return pinned if pinned is not None else SessionDataSource.set_remote_db()


@contextmanager
def operation_data_source(context=None):
    """Answer every session-source lookup in the block with one API selection.

    A migration resolves its unbound models' DataSource once instead of once per
    model (MetaTables #63). ``context`` is a runtime context the caller already
    read; a nested block keeps the outer selection.
    """
    pinned = _operation_data_source.get()
    if pinned is not None:
        yield pinned
        return
    source = SessionDataSource.set_remote_db() if context is None else SessionDataSource._select(context)
    token = _operation_data_source.set(source)
    try:
        yield source
    finally:
        _operation_data_source.reset(token)


TimeIndexTableUpdateDetails.model_rebuild()
TimeIndexTableUpdate.model_rebuild()
TimeIndexedProfile.model_rebuild()
TimeIndexMetaTable.model_rebuild()
DataSource.model_rebuild()
MetaTableRequestFields.model_rebuild()
MetaTableRegistrationRequest.model_rebuild()
ManagedMetaTableCollectionCreateRow.model_rebuild()
ManagedTimeIndexMetaTableCollectionCreateRow.model_rebuild()
TimeIndexMetaTableRegistrationRequest.model_rebuild()
MetaTable.model_rebuild()


__all__ = [
    "AlembicManagementRequest",
    "BaseColumnMetaData",
    "BaseUpdateStatistics",
    "ColumnMetaData",
    "TimeIndexTableUpdate",
    "TimeIndexTableUpdateDetails",
    "DataSource",
    "LastUpdateIndexTimePayload",
    "LastUpdateMultiIndexStatsPayload",
    "TableUpdateRun",
    "ManagedMetaTableFinalizeRequest",
    "ManagedMetaTableFinalizeResponse",
    "ManagedMetaTableFinalizeTableResult",
    "ManagedMetaTableCollectionCreateRow",
    "ManagedTimeIndexMetaTableCollectionCreateRow",
    "MetaTable",
    "MetaTableCascadeDeleteRequest",
    "MetaTableCascadeDeleteResponse",
    "MetaTableCascadeDeletedTimeIndexMetaTable",
    "MetaTableCascadeDeletedMetaTable",
    "MetaTableImpact",
    "MetaTableImpactBlocker",
    "MetaTableImpactEdge",
    "MetaTableImpactNode",
    "MetaTableMigrationConnection",
    "MetaTableMigrationConnectionRequest",
    "MetaTableColumnContract",
    "MetaTableColumnPayload",
    "MetaTableCompiledSQLOperation",
    "MetaTableCompiledSQLDialect",
    "MetaTableCompiledSQLParamstyle",
    "MetaTableCompiledSQLTransaction",
    "MetaTableCompiledSQLVersion",
    "MetaTableContract",
    "MetaTableForeignKeyPayload",
    "MetaTableIndexPayload",
    "MetaTableManagementMode",
    "MetaTableSchemaManagementMode",
    "MetaTableOperation",
    "MetaTableOperationLimits",
    "MetaTablePhysicalContract",
    "MetaTableRequestFields",
    "MetaTableRegistrationRequest",
    "SchemaManagementRequest",
    "MetaTableStatementPayload",
    "MetaTableTransactionGuardError",
    "MetaTableTransactionStatement",
    "MetaTableValidateContractRequest",
    "MetaTableWriteOperation",
    "PodDataSource",
    "SessionDataSource",
    "COMPILED_SQL_V1",
    "TableMetaData",
    "TableUpdateNode",
    "TimeIndexMetaTable",
    "TimeIndexedProfile",
    "TimeIndexedProfileBase",
    "TimeIndexedProfileDoesNotExist",
    "TimeIndexMetaTableRegistrationRequest",
    "UpdateBatchResponse",
    "UpdateStatistics",
    "build_last_update_index_time_payload",
    "combine_index_min_max_stats",
    "get_index_progress_chunk_stats",
    "get_session_data_source",
    "request_to_datetime",
]
