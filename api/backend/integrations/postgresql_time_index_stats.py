"""Read current time-index maxima from one catalog-approved PostgreSQL table."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from psycopg2 import sql

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.runtime_data_sources import RuntimeDataSource
from api.backend.integrations.sqlite_connection import configure_cursor


class PhysicalIndexStatisticsError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PhysicalIndexStatistics:
    global_max: str | None
    coordinate_max: dict[str, Any]


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PhysicalIndexStatisticsError("invalid_time_index_identity")
    return value


def _timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise PhysicalIndexStatisticsError("invalid_physical_time_index")


def fetch_postgresql_index_statistics(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: tuple[str, ...],
    max_coordinates: int = 10_000,
) -> PhysicalIndexStatistics:
    """Fetch the global and per-coordinate maximum without exposing arbitrary SQL."""
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    if len(set(dimensions)) != len(dimensions) or len(dimensions) > 8:
        raise PhysicalIndexStatisticsError("invalid_time_index_identity")
    source.capabilities.require_operation(
        operation="time_index_statistics_refresh",
        access="read",
        capability="supports_time_indexed_fetch",
    )
    relation = sql.Identifier(schema, table_name)
    with open_postgresql_connection(
        source, access="read", operation="time_index_statistics_refresh"
    ) as connection:
        try:
            with connection.cursor() as cursor:
                configure_cursor(cursor, readonly=True, statement_timeout_ms=30000)
                cursor.execute(
                    sql.SQL("SELECT MAX({}) FROM {}").format(sql.Identifier(time_name), relation)
                )
                global_max = _timestamp(cursor.fetchone()[0])
                coordinate_max: dict[str, Any] = {}
                if dimensions and global_max is not None:
                    names = sql.SQL(", ").join(sql.Identifier(name) for name in dimensions)
                    cursor.execute(
                        sql.SQL("SELECT {}, MAX({}) FROM {} GROUP BY {} LIMIT %s").format(
                            names, sql.Identifier(time_name), relation, names
                        ),
                        (max_coordinates + 1,),
                    )
                    rows = cursor.fetchall()
                    if len(rows) > max_coordinates:
                        raise PhysicalIndexStatisticsError("too_many_index_coordinates")
                    for row in rows:
                        branch = coordinate_max
                        for value in row[: len(dimensions) - 1]:
                            branch = branch.setdefault(str(value), {})
                        branch[str(row[len(dimensions) - 1])] = _timestamp(row[-1])
            connection.rollback()
        except DATABASE_ERRORS:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIndexStatisticsError("time_index_statistics_failed") from None
    return PhysicalIndexStatistics(global_max=global_max, coordinate_max=coordinate_max)
