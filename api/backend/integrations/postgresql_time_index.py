"""Bounded time-index tail reads from one catalog-resolved PostgreSQL table."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from api.backend.integrations.postgresql_connection import open_postgresql_connection
from api.backend.integrations.postgresql_snapshot import PhysicalSnapshotPage
from api.backend.integrations.runtime_data_sources import RuntimeDataSource


class TimeIndexReadError(RuntimeError):
    """A safe machine code for invalid input or physical query failure."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise TimeIndexReadError("invalid_time_index_identity")
    return value


def _filter_value(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise TimeIndexReadError("invalid_dimension_filter")
    if isinstance(value, str):
        if len(value) > 1024:
            raise TimeIndexReadError("invalid_dimension_filter")
        return value
    if isinstance(value, (bool, int, float, Decimal, date, datetime)):
        return value
    raise TimeIndexReadError("invalid_dimension_filter")


def fetch_postgresql_time_index_tail(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    dimension_filters: Mapping[str, Sequence[object]] | None,
    columns: Sequence[str] | None,
    limit: int,
    offset: int,
    ascending: bool = False,
) -> PhysicalSnapshotPage:
    """Read a deterministic page ordered by time then identity dimensions."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise TimeIndexReadError("invalid_tail_limit")
    if type(offset) is not int or not 0 <= offset <= 1_000_000:
        raise TimeIndexReadError("invalid_tail_offset")
    if type(ascending) is not bool:
        raise TimeIndexReadError("invalid_tail_order")
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_column = _identifier(time_index_name)
    known_columns = {_identifier(column) for column in allowed_columns}
    dimensions = tuple(_identifier(dimension) for dimension in identity_dimensions)
    if time_column not in known_columns or not set(dimensions) <= known_columns:
        raise TimeIndexReadError("invalid_time_index_identity")
    if columns is None:
        projection = sql.SQL("*")
    else:
        requested = tuple(_identifier(column) for column in columns)
        if not requested or len(requested) > 128 or len(set(requested)) != len(requested):
            raise TimeIndexReadError("invalid_tail_columns")
        if not set(requested) <= known_columns:
            raise TimeIndexReadError("invalid_tail_columns")
        projection = sql.SQL(", ").join(sql.Identifier(column) for column in requested)

    filters = dimension_filters or {}
    if not isinstance(filters, Mapping) or not set(filters) <= set(dimensions):
        raise TimeIndexReadError("invalid_dimension_filter")
    where_clauses: list[sql.Composable] = []
    parameters: list[object] = []
    for dimension in dimensions:
        if dimension not in filters:
            continue
        values = filters[dimension]
        if (
            not isinstance(values, Sequence)
            or isinstance(values, (str, bytes, bytearray))
            or not 1 <= len(values) <= 100
        ):
            raise TimeIndexReadError("invalid_dimension_filter")
        where_clauses.append(
            sql.SQL("{} IN ({})").format(
                sql.Identifier(dimension),
                sql.SQL(", ").join(sql.Placeholder() for _ in values),
            )
        )
        parameters.extend(_filter_value(value) for value in values)
        if len(parameters) > 500:
            raise TimeIndexReadError("invalid_dimension_filter")
    where_sql = (
        sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where_clauses)
        if where_clauses
        else sql.SQL("")
    )
    order_direction = sql.SQL("ASC" if ascending else "DESC")
    order_columns = [time_column, *dimensions]
    order_sql = sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(column), order_direction)
        for column in order_columns
    )
    statement = sql.SQL("SELECT {} FROM {}{} ORDER BY {} LIMIT %s OFFSET %s").format(
        projection,
        sql.Identifier(schema, table_name),
        where_sql,
        order_sql,
    )
    source.capabilities.require_operation(
        operation="time_index_tail",
        access="read",
        capability="supports_time_indexed_fetch",
    )
    with open_postgresql_connection(source, access="read", operation="time_index_tail") as connection:
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = 15000")
                cursor.execute("SET LOCAL lock_timeout = 5000")
                cursor.execute(statement, (*parameters, limit + 1, offset))
                fetched = cursor.fetchmany(limit + 1)
                rows = tuple(dict(row) for row in fetched[:limit])
            connection.rollback()
        except psycopg2.Error:
            try:
                connection.rollback()
            except psycopg2.Error:
                pass
            raise TimeIndexReadError("time_index_tail_failed") from None
    return PhysicalSnapshotPage(
        rows=rows,
        limit=limit,
        offset=offset,
        has_more=len(fetched) > limit,
    )
