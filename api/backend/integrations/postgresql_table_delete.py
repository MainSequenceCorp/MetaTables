"""Restrictive PostgreSQL table drop for one catalog-resolved physical identity."""

from __future__ import annotations

from psycopg2 import sql

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.runtime_data_sources import RuntimeDataSource
from api.backend.integrations.sqlite_connection import configure_cursor, drop_relations


class PhysicalTableDeleteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PhysicalTableDeleteOutcomeUnknown(PhysicalTableDeleteError):
    def __init__(self):
        super().__init__("physical_table_delete_outcome_unknown")


def drop_postgresql_table(
    *, source: RuntimeDataSource, physical_schema: str | None, physical_table_name: str
) -> None:
    """Drop only the selected table, never its dependents, with a definite rollback."""
    schema = physical_schema or source.connection.default_schema
    if not isinstance(schema, str) or not schema or "\x00" in schema:
        raise PhysicalTableDeleteError("invalid_physical_identity")
    if not isinstance(physical_table_name, str) or not physical_table_name or "\x00" in physical_table_name:
        raise PhysicalTableDeleteError("invalid_physical_identity")
    source.capabilities.require_operation(
        operation="delete_physical_table", access="write", capability="supports_table_ddl"
    )
    with open_postgresql_connection(source, access="write", operation="delete_physical_table") as connection:
        try:
            with connection.cursor() as cursor:
                configure_cursor(cursor, readonly=False, statement_timeout_ms=45000)
                drop_relations(cursor, [sql.Identifier(schema, physical_table_name)])
        except DATABASE_ERRORS:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalTableDeleteError("physical_table_delete_failed") from None
        try:
            connection.commit()
        except DATABASE_ERRORS:
            raise PhysicalTableDeleteOutcomeUnknown() from None
