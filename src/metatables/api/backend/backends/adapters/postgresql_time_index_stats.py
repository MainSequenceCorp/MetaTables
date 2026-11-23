"""Read time-index statistics from one catalog-approved PostgreSQL or SQLite table."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from psycopg2 import sql

from metatables.api.backend.backends.adapters.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from metatables.api.backend.backends.adapters.sqlite_connection import configure_cursor
from metatables.api.backend.backends.adapters.table_cursor import table_cursor
from metatables.api.backend.backends.contracts import (
    PhysicalIndexStatistics,
    PhysicalIndexStatisticsError,
)
from metatables.api.backend.domain.index_statistics import coordinate_key
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource

# The most index coordinates whose statistics the catalog stores for one table.
MAX_INDEX_COORDINATES = 10_000


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PhysicalIndexStatisticsError("invalid_time_index_identity")
    return value


def _timestamp(value: object, error: type[Exception] = PhysicalIndexStatisticsError) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise error("invalid_physical_time_index")


def rebuild_index_statistics(
    cursor,
    relation: sql.Composable,
    time_name: str,
    dimensions: Sequence[str],
    *,
    error: type[Exception],
    column_types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The statistics the catalog stores for a time-index table, read from all its rows.

    ``_GLOBAL_`` holds the table's earliest and latest time; ``index_progress`` and
    ``index_min`` hold each coordinate's latest and earliest time, nested by dimension
    and keyed by ``coordinate_key`` with the catalog's ``column_types``. The chunk
    insert, the tail delete and compiled-SQL writes all store this value, so it never
    keeps a coordinate whose rows are gone (MetaTables #117). ``cursor`` returns rows
    as mappings; more than ``MAX_INDEX_COORDINATES`` coordinates raise
    ``error("too_many_index_coordinates")``. An empty table has a null ``_GLOBAL_``.
    """
    types = column_types or {}
    cursor.execute(
        sql.SQL("SELECT MIN({time}) AS low, MAX({time}) AS high FROM {relation}").format(
            time=sql.Identifier(time_name), relation=relation
        )
    )
    extrema = cursor.fetchone() or {}
    low, high = _timestamp(extrema.get("low"), error), _timestamp(extrema.get("high"), error)
    progress: dict[str, Any] = {}
    minimum: dict[str, Any] = {}
    if dimensions and high is not None:
        names = sql.SQL(", ").join(sql.Identifier(name) for name in dimensions)
        cursor.execute(
            sql.SQL(
                "SELECT {names}, MIN({time}) AS low, MAX({time}) AS high "
                f"FROM {{relation}} GROUP BY {{names}} LIMIT {MAX_INDEX_COORDINATES + 1}"
            ).format(names=names, time=sql.Identifier(time_name), relation=relation)
        )
        rows = cursor.fetchall()
        if len(rows) > MAX_INDEX_COORDINATES:
            raise error("too_many_index_coordinates")
        for row in rows:
            upper, lower = progress, minimum
            for name in dimensions[:-1]:
                upper = upper.setdefault(coordinate_key(row[name], types.get(name)), {})
                lower = lower.setdefault(coordinate_key(row[name], types.get(name)), {})
            key = coordinate_key(row[dimensions[-1]], types.get(dimensions[-1]))
            upper[key] = _timestamp(row["high"], error)
            lower[key] = _timestamp(row["low"], error)
    return {"_GLOBAL_": {"min": low, "max": high}, "index_progress": progress, "index_min": minimum}


def rebuild_postgresql_index_statistics(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: tuple[str, ...],
    column_types: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Rebuild one table's statistics in a read-only transaction of ``source``'s identity.

    On the local runtime that transaction is the request's own, so the rebuild sees
    the request's uncommitted writes; elsewhere it sees what has committed.
    """
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    if len(set(dimensions)) != len(dimensions) or len(dimensions) > 8:
        raise PhysicalIndexStatisticsError("invalid_time_index_identity")
    with open_postgresql_connection(
        source, access="read", operation="time_index_statistics_rebuild"
    ) as connection:
        try:
            with table_cursor(connection, writable=False, timeout=45000) as cursor:
                stats = rebuild_index_statistics(
                    cursor, sql.Identifier(schema, table_name), time_name, dimensions,
                    error=PhysicalIndexStatisticsError, column_types=column_types,
                )
            connection.rollback()
        except DATABASE_ERRORS as exc:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIndexStatisticsError("time_index_statistics_failed") from exc
        except PhysicalIndexStatisticsError:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise
    return stats


def fetch_postgresql_index_statistics(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: tuple[str, ...],
    max_coordinates: int = 10_000,
    column_types: Mapping[str, str] | None = None,
) -> PhysicalIndexStatistics:
    """Fetch the global and per-coordinate maximum without exposing arbitrary SQL."""
    types = column_types or {}
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    if len(set(dimensions)) != len(dimensions) or len(dimensions) > 8:
        raise PhysicalIndexStatisticsError("invalid_time_index_identity")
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
                        for name, value in zip(dimensions[:-1], row):
                            branch = branch.setdefault(coordinate_key(value, types.get(name)), {})
                        last = coordinate_key(row[len(dimensions) - 1], types.get(dimensions[-1]))
                        branch[last] = _timestamp(row[-1])
            connection.rollback()
        except DATABASE_ERRORS as exc:
            try:
                connection.rollback()
            except DATABASE_ERRORS:
                pass
            raise PhysicalIndexStatisticsError("time_index_statistics_failed") from exc
    return PhysicalIndexStatistics(global_max=global_max, coordinate_max=coordinate_max)
