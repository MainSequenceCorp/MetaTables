"""Bounded PostgreSQL reads of one authorized physical MetaTable.

This adapter accepts a catalog-resolved physical identity. It never accepts
caller SQL or a caller-supplied relation name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from api.backend.integrations.postgresql_connection import open_postgresql_connection
from api.backend.integrations.runtime_data_sources import RuntimeDataSource


class PhysicalSnapshotError(RuntimeError):
    """A safe code that excludes SQL, connection parameters, and row data."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PhysicalSnapshotPage:
    rows: tuple[dict[str, Any], ...]
    limit: int
    offset: int
    has_more: bool

    @property
    def next_offset(self) -> int | None:
        return self.offset + self.limit if self.has_more else None


def fetch_postgresql_table_snapshot(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    limit: int,
    offset: int,
    statement_timeout_ms: int = 15000,
) -> PhysicalSnapshotPage:
    """Read a page using a read-only transaction and server-side time limits.

    The caller resolves the relation from the authorized catalog record. One
    extra row determines `has_more` without leaking the full table count.
    """
    if type(limit) is not int or not 1 <= limit <= 500:
        raise PhysicalSnapshotError("invalid_snapshot_limit")
    if type(offset) is not int or not 0 <= offset <= 1_000_000:
        raise PhysicalSnapshotError("invalid_snapshot_offset")
    if type(statement_timeout_ms) is not int or not 1 <= statement_timeout_ms <= 30000:
        raise PhysicalSnapshotError("invalid_snapshot_timeout")
    schema = physical_schema or source.connection.default_schema
    if not isinstance(schema, str) or not schema or "\x00" in schema:
        raise PhysicalSnapshotError("invalid_physical_identity")
    if (
        not isinstance(physical_table_name, str)
        or not physical_table_name
        or "\x00" in physical_table_name
    ):
        raise PhysicalSnapshotError("invalid_physical_identity")
    source.capabilities.require_operation(
        operation="meta_table_data_snapshot",
        access="read",
        capability="supports_compiled_select",
    )
    statement = sql.SQL("SELECT * FROM {} LIMIT %s OFFSET %s").format(
        sql.Identifier(schema, physical_table_name)
    )
    with open_postgresql_connection(
        source, access="read", operation="meta_table_data_snapshot"
    ) as connection:
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = %s", (statement_timeout_ms,))
                cursor.execute("SET LOCAL lock_timeout = %s", (min(statement_timeout_ms, 5000),))
                cursor.execute(statement, (limit + 1, offset))
                fetched = cursor.fetchmany(limit + 1)
                rows = tuple(dict(row) for row in fetched[:limit])
            connection.rollback()
        except psycopg2.Error:
            try:
                connection.rollback()
            except psycopg2.Error:
                pass
            raise PhysicalSnapshotError("physical_snapshot_failed") from None
    return PhysicalSnapshotPage(
        rows=rows,
        limit=limit,
        offset=offset,
        has_more=len(fetched) > limit,
    )
