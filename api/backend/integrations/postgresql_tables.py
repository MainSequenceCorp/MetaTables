"""PostgreSQL physical table creation from a normalized MetaTable contract.

This adapter owns one DataSource transaction. Catalog authorization and the
physical-operation journal are separate caller responsibilities.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from psycopg2 import sql

from api.backend.contracts.table_contracts import (
    POSTGRES_SERVER_GENERATED_UUID_DEFAULT,
    SUPPORTED_ON_DELETE_ACTIONS,
)
from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.runtime_data_sources import RuntimeDataSource

_POSTGRES_TYPES = {
    "float": "DOUBLE PRECISION",
    "float64": "DOUBLE PRECISION",
    "float32": "REAL",
    "double": "DOUBLE PRECISION",
    "real": "REAL",
    "int": "BIGINT",
    "int64": "BIGINT",
    "int32": "INTEGER",
    "int16": "SMALLINT",
    "int8": "SMALLINT",
    "uint64": "NUMERIC(20, 0)",
    "uint32": "BIGINT",
    "uint16": "INTEGER",
    "uint8": "SMALLINT",
    "category": "BIGINT",
    "date": "DATE",
    "datetime.date": "DATE",
    "datetime": "TIMESTAMP WITH TIME ZONE",
    "datetime.datetime": "TIMESTAMP WITH TIME ZONE",
    "datetime64[ns, utc]": "TIMESTAMP WITH TIME ZONE",
    "timestamp with time zone": "TIMESTAMP WITH TIME ZONE",
    "object": "TEXT",
    "string": "TEXT",
    "str": "TEXT",
    "text": "TEXT",
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "decimal": "NUMERIC(32, 18)",
    "numeric": "NUMERIC(32, 18)",
    "uuid": "UUID",
    "json": "JSONB",
    "jsonb": "JSONB",
}
_BACKEND_ALIASES = {
    "datetime": "TIMESTAMP WITH TIME ZONE",
    "timestamp with time zone": "TIMESTAMP WITH TIME ZONE",
}
_SAFE_TYPE = re.compile(r"[A-Za-z0-9_(), ]+\Z")
_SAFE_METHOD = re.compile(r"[a-z][a-z0-9_]*\Z")


class PhysicalTableError(ValueError):
    """A code-only physical DDL error that cannot leak connection material."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PhysicalTableOutcomeUnknown(PhysicalTableError):
    """The server may have committed even though its acknowledgement was lost."""

    def __init__(self):
        super().__init__("physical_table_outcome_unknown")


def _column_type(column: Mapping[str, Any]) -> str:
    logical = str(column.get("data_type") or "").strip().lower()
    if logical == "uuid":
        return "UUID"
    backend = str(column.get("backend_type") or "").strip()
    if backend:
        if not _SAFE_TYPE.fullmatch(backend):
            raise PhysicalTableError("invalid_backend_type")
        return _BACKEND_ALIASES.get(backend.lower(), backend)
    mapped = _POSTGRES_TYPES.get(logical)
    if mapped is None:
        raise PhysicalTableError("unsupported_column_type")
    return mapped


def _column_sql(column: Mapping[str, Any], *, management_mode: str) -> sql.Composable:
    name = column.get("name")
    if not isinstance(name, str) or not name or "\x00" in name:
        raise PhysicalTableError("invalid_column_name")
    fragments: list[sql.Composable] = [sql.Identifier(name), sql.SQL(_column_type(column))]
    server_default = str(column.get("server_default") or "").strip()
    if (
        not server_default
        and management_mode == "platform_managed"
        and column.get("primary_key")
        and str(column.get("data_type") or "").lower() == "uuid"
    ):
        server_default = POSTGRES_SERVER_GENERATED_UUID_DEFAULT
    if server_default:
        if (
            server_default != POSTGRES_SERVER_GENERATED_UUID_DEFAULT
            or not column.get("primary_key")
            or str(column.get("data_type") or "").lower() != "uuid"
        ):
            raise PhysicalTableError("unsupported_server_default")
        fragments.append(sql.SQL("DEFAULT gen_random_uuid()"))
    if not column.get("nullable", True) or column.get("primary_key"):
        fragments.append(sql.SQL("NOT NULL"))
    if column.get("unique"):
        fragments.append(sql.SQL("UNIQUE"))
    return sql.SQL(" ").join(fragments)


def _create_statements(
    *,
    schema_name: str,
    table_name: str,
    contract: Mapping[str, Any],
    management_mode: str,
    foreign_key_targets: Mapping[str, tuple[str, str]],
    if_not_exists: bool,
) -> tuple[list[sql.Composable], int]:
    if not schema_name or not table_name or "\x00" in schema_name + table_name:
        raise PhysicalTableError("invalid_physical_identity")
    columns = contract.get("columns")
    if not isinstance(columns, list) or not columns:
        raise PhysicalTableError("missing_columns")
    definitions = [_column_sql(column, management_mode=management_mode) for column in columns]
    primary_key_columns = [column["name"] for column in columns if column.get("primary_key")]
    if primary_key_columns:
        definitions.append(
            sql.SQL("PRIMARY KEY ({})").format(
                sql.SQL(", ").join(sql.Identifier(name) for name in primary_key_columns)
            )
        )
    for foreign_key in contract.get("foreign_keys") or []:
        target = foreign_key_targets.get(str(foreign_key.get("target_meta_table_uid")))
        if target is None:
            raise PhysicalTableError("foreign_key_target_not_found")
        on_delete = str(foreign_key.get("on_delete") or "restrict").lower()
        if on_delete not in SUPPORTED_ON_DELETE_ACTIONS:
            raise PhysicalTableError("unsupported_on_delete")
        constraint = (
            sql.SQL("CONSTRAINT {} ").format(sql.Identifier(foreign_key["name"]))
            if foreign_key.get("name")
            else sql.SQL("")
        )
        definitions.append(
            sql.SQL("{}FOREIGN KEY ({}) REFERENCES {} ({}) ON DELETE {}").format(
                constraint,
                sql.SQL(", ").join(sql.Identifier(name) for name in foreign_key["source_columns"]),
                sql.Identifier(*target),
                sql.SQL(", ").join(sql.Identifier(name) for name in foreign_key["target_columns"]),
                sql.SQL(on_delete.upper()),
            )
        )
    qualified = sql.Identifier(schema_name, table_name)
    statements: list[sql.Composable] = [
        sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema_name)),
        sql.SQL("CREATE TABLE {}{} ({})").format(
            sql.SQL("IF NOT EXISTS ") if if_not_exists else sql.SQL(""),
            qualified,
            sql.SQL(", ").join(definitions),
        ),
    ]
    indexes = contract.get("indexes") or []
    for index in indexes:
        if index.get("expression"):
            raise PhysicalTableError("unsupported_index_expression")
        method = str(index.get("method") or "btree").strip().lower()
        if not _SAFE_METHOD.fullmatch(method):
            raise PhysicalTableError("invalid_index_method")
        index_name = index.get("name")
        if index_name:
            statements.append(
                sql.SQL("CREATE {}INDEX IF NOT EXISTS {} ON {} USING {} ({})").format(
                    sql.SQL("UNIQUE ") if index.get("unique") else sql.SQL(""),
                    sql.Identifier(index_name),
                    qualified,
                    sql.SQL(method),
                    sql.SQL(", ").join(sql.Identifier(name) for name in index["columns"]),
                )
            )
        else:
            statements.append(
                sql.SQL("CREATE {}INDEX ON {} USING {} ({})").format(
                    sql.SQL("UNIQUE ") if index.get("unique") else sql.SQL(""),
                    qualified,
                    sql.SQL(method),
                    sql.SQL(", ").join(sql.Identifier(name) for name in index["columns"]),
                )
            )
    return statements, len(indexes)


def create_physical_table(
    *,
    source: RuntimeDataSource,
    schema_name: str | None,
    table_name: str,
    contract: Mapping[str, Any],
    management_mode: str = "platform_managed",
    foreign_key_targets: Mapping[str, tuple[str, str]] | None = None,
    if_not_exists: bool = True,
) -> dict[str, Any]:
    """Create one owned table and indexes, committing only after all DDL succeeds.

    The caller supplies catalog-validated foreign-key targets from the same
    DataSource. This function never changes the catalog or operation journal.
    """
    if management_mode != "platform_managed":
        raise PhysicalTableError("external_table_creation_not_supported")
    source.capabilities.require_operation(
        operation="create_physical_table", access="write", capability="supports_table_ddl"
    )
    resolved_schema = schema_name or source.connection.default_schema
    statements, index_count = _create_statements(
        schema_name=resolved_schema,
        table_name=table_name,
        contract=contract,
        management_mode=management_mode,
        foreign_key_targets=foreign_key_targets or {},
        if_not_exists=if_not_exists,
    )
    with open_postgresql_connection(
        source, access="write", operation="create_physical_table"
    ) as connection:
        try:
            with connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        except DATABASE_ERRORS:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalTableError("physical_table_creation_failed") from None
        try:
            connection.commit()
        except DATABASE_ERRORS:
            raise PhysicalTableOutcomeUnknown() from None
    return {
        "created_or_already_exists": True,
        "schema_name": resolved_schema,
        "table_name": table_name,
        "index_count": index_count,
    }
