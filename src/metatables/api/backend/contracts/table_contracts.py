"""API-independent normalization of the relational MetaTable contract.

Physical database
existence, foreign-key target visibility, and DataSource storage access are
checked by later service operations, not this neutral payload validator.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

TABLE_CONTRACT_VERSION = "relational-table.v1"
SUPPORTED_ON_DELETE_ACTIONS = frozenset({"cascade", "restrict", "set null", "no action"})
IDENTIFIER_RE = re.compile(r"^(?!\d)\w+$", re.UNICODE)
SAFE_POSTGRES_TYPE_RE = re.compile(r"^[A-Za-z0-9_(), ]+$")
POSTGRES_SERVER_GENERATED_UUID_DEFAULT = "gen_random_uuid()"


class ContractValidationError(ValueError):
    """A table contract violates the neutral catalog payload contract."""

    def __init__(self, message: str, *, code: str, field: str, extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.field = field
        self.extra = extra or {}


def _required_string(value: Any, *, field: str, max_length: int | None = None) -> str:
    if isinstance(value, UUID):
        normalized = str(value)
    elif isinstance(value, str):
        normalized = value.strip()
    else:
        normalized = ""
    if not normalized:
        raise ContractValidationError(f"{field} is required.", code="required", field=field)
    if max_length is not None and len(normalized) > max_length:
        raise ContractValidationError(
            f"{field} must be at most {max_length} characters.",
            code="max_length",
            field=field,
        )
    return normalized


def external_identifier(value, *, field):
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 128 or "\x00" in value:
        raise ContractValidationError("Expected 1–128 non-NUL characters", code="invalid_identifier", field=field)
    return value


def _optional_identifier(value: Any, *, field: str) -> str | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    normalized = _required_string(value, field=field, max_length=63)
    if not IDENTIFIER_RE.match(normalized):
        raise ContractValidationError(
            f"{field} value {normalized!r} must be a SQL identifier made of letters, numbers, and underscores.",
            code="invalid_identifier",
            field=field,
            extra={"invalid_value": normalized},
        )
    return normalized


def _optional_schema(value: Any, *, field: str) -> str | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    normalized = _required_string(value, field=field, max_length=128)
    if "\x00" in normalized:
        raise ContractValidationError(
            f"{field} value {normalized!r} must be a SQL schema name.",
            code="invalid_schema_name",
            field=field,
            extra={"invalid_value": normalized},
        )
    return normalized


def _column_name(value: Any, *, field: str) -> str:
    normalized = _required_string(value, field=field, max_length=128)
    if "\x00" in normalized:
        raise ContractValidationError(
            f"{field} value {normalized!r} must be a PostgreSQL column name.",
            code="invalid_column_name",
            field=field,
            extra={"invalid_value": normalized},
        )
    return normalized


def _column_list(value: Any, *, field: str, external: bool = False) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ContractValidationError(
            f"{field} must be a non-empty list of column names.",
            code="invalid_column_list",
            field=field,
        )
    normalize = external_identifier if external else _column_name
    return [normalize(item, field=f"{field}[]") for item in value]


def _normalize_encryption(value: Any, *, field: str) -> dict[str, str] | None:
    """``{"secret": name}`` for an application-encrypted column (ADR 0025), else None."""
    if value in (None, "", {}):
        return None
    if not isinstance(value, Mapping) or set(value) - {"secret"}:
        raise ContractValidationError(
            f"{field} must be an object with a 'secret' name.", code="invalid_encryption", field=field,
        )
    secret = _required_string(value.get("secret"), field=f"{field}.secret", max_length=255)
    if "\x00" in secret or any(ch.isspace() for ch in secret):
        raise ContractValidationError(
            f"{field}.secret must be a Secret name.", code="invalid_encryption", field=f"{field}.secret",
        )
    return {"secret": secret}


def _normalize_columns(columns: Any, *, management_mode: str | None) -> list[dict[str, Any]]:
    if not isinstance(columns, list) or not columns:
        raise ContractValidationError(
            "table_contract.columns must be a non-empty list.",
            code="invalid_columns",
            field="table_contract.columns",
        )
    result: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for position, column in enumerate(columns):
        if not isinstance(column, Mapping):
            raise ContractValidationError(
                "Every table_contract.columns entry must be an object.",
                code="invalid_column",
                field="table_contract.columns",
            )
        name = (external_identifier(column.get("name"), field="columns.name") if management_mode == "external_registered" else _column_name(column.get("name"), field=f"table_contract.columns[{position}].name"))
        if name in seen_names:
            raise ContractValidationError(
                f"Duplicate column name {name!r}.",
                code="duplicate_column",
                field="table_contract.columns",
            )
        seen_names.add(name)
        data_type = _required_string(
            column.get("data_type"),
            field=f"table_contract.columns[{position}].data_type",
            max_length=100,
        )
        backend_type = column.get("backend_type")
        if backend_type not in (None, ""):
            backend_type = _required_string(
                backend_type,
                field=f"table_contract.columns[{position}].backend_type",
                max_length=128,
            )
            if management_mode != "external_registered" and not SAFE_POSTGRES_TYPE_RE.match(backend_type):
                raise ContractValidationError(
                    "backend_type contains unsupported characters.",
                    code="invalid_backend_type",
                    field=f"table_contract.columns[{position}].backend_type",
                )
        try:
            ordinal = int(column.get("ordinal_position", position))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ContractValidationError(
                "ordinal_position must be an integer.",
                code="invalid_ordinal_position",
                field=f"table_contract.columns[{position}].ordinal_position",
            ) from exc
        normalized = {
            "name": name,
            "logical_name": column.get("logical_name") or None,
            "data_type": data_type,
            "backend_type": backend_type or None,
            "nullable": bool(column.get("nullable", True)),
            "primary_key": bool(column.get("primary_key", False)),
            "unique": bool(column.get("unique", False)),
            "ordinal_position": ordinal,
            "description": column.get("description") or "",
            "label": column.get("label") or "",
            **({"default": column["default"]} if "default" in column else {}),
        }
        if "server_default" in column:
            server_default = str(column.get("server_default") or "").strip()
            if server_default:
                normalized["server_default"] = server_default
        encryption = _normalize_encryption(column.get("encryption"), field=f"table_contract.columns[{position}].encryption")
        if encryption is not None:
            if management_mode == "external_registered":
                raise ContractValidationError(
                    "External tables cannot declare encrypted columns.",
                    code="encrypted_column_external", field=f"table_contract.columns[{position}].encryption",
                )
            if data_type.strip().lower() not in {"string", "text"}:
                raise ContractValidationError(
                    f"Column {name!r} is encrypted and must be a string column, not {data_type!r}.",
                    code="encrypted_column_type", field=f"table_contract.columns[{position}].data_type",
                )
            reasons = [label for flag, label in (
                (normalized["primary_key"], "a primary key"), (normalized["unique"], "unique"),
                (normalized.get("server_default"), "server-defaulted"),
            ) if flag]
            if reasons:
                raise ContractValidationError(
                    f"Column {name!r} is encrypted and cannot be {', '.join(reasons)}: an encrypted "
                    "value is random on every write, so equality on it means nothing.",
                    code="encrypted_column_key", field=f"table_contract.columns[{position}]",
                )
            normalized["encryption"] = encryption
        if (
            normalized["primary_key"]
            and normalized["data_type"].strip().lower() == "uuid"
            and (normalized.get("server_default") or management_mode == "platform_managed")
        ):
            normalized["server_default"] = (
                normalized.get("server_default") or POSTGRES_SERVER_GENERATED_UUID_DEFAULT
            )
        result.append(normalized)
    return result


def _normalize_indexes(indexes: Any, *, column_names: set[str], external: bool = False) -> list[dict[str, Any]]:
    if indexes in (None, ""):
        return []
    if not isinstance(indexes, list):
        raise ContractValidationError(
            "table_contract.indexes must be a list.",
            code="invalid_indexes",
            field="table_contract.indexes",
        )
    result = []
    for position, index in enumerate(indexes):
        if not isinstance(index, Mapping):
            raise ContractValidationError(
                "Every table_contract.indexes entry must be an object.",
                code="invalid_index",
                field="table_contract.indexes",
            )
        expression = index.get("expression")
        columns = index.get("columns") or []
        if expression in (None, ""):
            columns = _column_list(columns, field=f"table_contract.indexes[{position}].columns", external=external)
            missing = [name for name in columns if name not in column_names]
            if missing:
                raise ContractValidationError(
                    f"Index at position {position} references unknown columns: {missing}.",
                    code="unknown_index_column",
                    field="table_contract.indexes",
                )
        elif columns:
            columns = _column_list(columns, field=f"table_contract.indexes[{position}].columns", external=external)
        result.append(
            {
                "name": index.get("name"),
                "columns": columns,
                "unique": bool(index.get("unique", False)),
                "method": index.get("method") or None,
                "expression": expression or None,
            }
        )
    return result


def _normalize_foreign_keys(foreign_keys: Any, *, column_names: set[str], external: bool = False) -> list[dict[str, Any]]:
    if foreign_keys in (None, ""):
        return []
    if not isinstance(foreign_keys, list):
        raise ContractValidationError(
            "table_contract.foreign_keys must be a list.",
            code="invalid_foreign_keys",
            field="table_contract.foreign_keys",
        )
    result = []
    for position, foreign_key in enumerate(foreign_keys):
        if not isinstance(foreign_key, Mapping):
            raise ContractValidationError(
                "Every table_contract.foreign_keys entry must be an object.",
                code="invalid_foreign_key",
                field="table_contract.foreign_keys",
            )
        source_columns = _column_list(
            foreign_key.get("source_columns"),
            field=f"table_contract.foreign_keys[{position}].source_columns", external=external,
        )
        missing = [name for name in source_columns if name not in column_names]
        if missing:
            raise ContractValidationError(
                f"Foreign key references unknown source columns: {missing}.",
                code="unknown_foreign_key_column",
                field="table_contract.foreign_keys",
            )
        target_uid = _required_string(
            foreign_key.get("target_meta_table_uid"),
            field=f"table_contract.foreign_keys[{position}].target_meta_table_uid",
            max_length=64,
        )
        target_columns = _column_list(
            foreign_key.get("target_columns"),
            field=f"table_contract.foreign_keys[{position}].target_columns", external=external,
        )
        if len(source_columns) != len(target_columns):
            raise ContractValidationError(
                "Foreign key source_columns and target_columns must have the same length.",
                code="foreign_key_column_mismatch",
                field="table_contract.foreign_keys",
            )
        on_delete = (
            str(foreign_key.get("on_delete") or "restrict").strip().lower().replace("_", " ")
        )
        if on_delete not in SUPPORTED_ON_DELETE_ACTIONS:
            raise ContractValidationError(
                f"Unsupported foreign key on_delete action {on_delete!r}.",
                code="unsupported_on_delete",
                field=f"table_contract.foreign_keys[{position}].on_delete",
            )
        result.append(
            {
                "name": foreign_key.get("name"),
                "source_columns": source_columns,
                "target_meta_table_uid": target_uid,
                "target_columns": target_columns,
                "on_delete": on_delete,
            }
        )
    return result


def normalize_table_contract(
    payload: Mapping[str, Any],
    *,
    management_mode: str | None = None,
    allow_platform_managed_physical_table_name: bool = False,
) -> dict[str, Any]:
    """Normalize the relational payload without a database connection."""
    if not isinstance(payload, Mapping):
        raise ContractValidationError(
            "table_contract must be an object.", code="invalid_contract", field="table_contract"
        )
    version = payload.get("version") or TABLE_CONTRACT_VERSION
    if version != TABLE_CONTRACT_VERSION:
        raise ContractValidationError(
            f"Unsupported table contract version {version!r}.",
            code="unsupported_contract_version",
            field="table_contract.version",
        )
    physical = payload.get("physical") or {}
    if not isinstance(physical, Mapping):
        raise ContractValidationError(
            "table_contract.physical must be an object.",
            code="invalid_physical",
            field="table_contract.physical",
        )
    physical_schema = (external_identifier(physical.get("schema") or None, field="table_contract.physical.schema") if management_mode == "external_registered" else _optional_schema(physical.get("schema"), field="table_contract.physical.schema"))
    physical_table_name = (external_identifier(physical.get("table_name"), field="table_contract.physical.table_name")
                           if management_mode == "external_registered" else _optional_identifier(
                               physical.get("table_name"), field="table_contract.physical.table_name"))
    relation_kind = physical.get("relation_kind", "table")
    if relation_kind not in {"table", "view"} or (relation_kind == "view" and management_mode != "external_registered"):
        raise ContractValidationError("Invalid physical relation kind", code="invalid_relation_kind", field="physical.relation_kind")
    is_platform_managed = management_mode == "platform_managed"
    if (
        is_platform_managed
        and physical_table_name is not None
        and not allow_platform_managed_physical_table_name
    ):
        raise ContractValidationError(
            "table_contract.physical.table_name is backend-owned for platform_managed MetaTables. Omit it from client registration and update payloads.",
            code="unsupported_platform_managed_physical_table_name",
            field="table_contract.physical.table_name",
        )
    if not is_platform_managed and physical_table_name is None:
        raise ContractValidationError(
            "table_contract.physical.table_name is required.",
            code="required",
            field="table_contract.physical.table_name",
        )
    columns = _normalize_columns(payload.get("columns"), management_mode=management_mode)
    column_names = {column["name"] for column in columns}
    indexes = _normalize_indexes(payload.get("indexes", []), column_names=column_names, external=management_mode == "external_registered")
    foreign_keys = _normalize_foreign_keys(
        payload.get("foreign_keys", []), column_names=column_names, external=management_mode == "external_registered"
    )
    encrypted = {column["name"] for column in columns if column.get("encryption")}
    if encrypted:
        for position, index in enumerate(indexes):
            if encrypted & set(index.get("columns") or ()):
                raise ContractValidationError(
                    f"Index {index.get('name') or position} covers an encrypted column.",
                    code="encrypted_column_indexed", field=f"table_contract.indexes[{position}]",
                )
        for position, foreign_key in enumerate(foreign_keys):
            if encrypted & set(foreign_key.get("source_columns") or ()):
                raise ContractValidationError(
                    f"Foreign key {foreign_key.get('name') or position} uses an encrypted column.",
                    code="encrypted_column_foreign_key", field=f"table_contract.foreign_keys[{position}]",
                )
    return {
        **dict(payload),
        "version": version,
        "physical": {
            **dict(physical),
            "schema": physical_schema,
            "relation_kind": relation_kind,
            "table_name": physical_table_name,
        },
        "columns": columns,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }
