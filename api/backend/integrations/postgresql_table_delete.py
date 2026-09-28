"""Restrictive PostgreSQL table drop for one catalog-resolved physical identity."""

from __future__ import annotations

import psycopg2
from psycopg2 import sql

from api.backend.integrations.postgresql_connection import open_postgresql_connection
from api.backend.integrations.runtime_data_sources import RuntimeDataSource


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
                cursor.execute("SET LOCAL statement_timeout = 45000")
                cursor.execute("SET LOCAL lock_timeout = 5000")
                cursor.execute(
                    sql.SQL("DROP TABLE IF EXISTS {} RESTRICT").format(
                        sql.Identifier(schema, physical_table_name)
                    )
                )
        except psycopg2.Error:
            try:
                connection.rollback()
            except psycopg2.Error:
                pass
            raise PhysicalTableDeleteError("physical_table_delete_failed") from None
        try:
            connection.commit()
        except psycopg2.Error:
            raise PhysicalTableDeleteOutcomeUnknown() from None
