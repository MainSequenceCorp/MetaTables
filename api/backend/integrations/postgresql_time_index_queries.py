"""Bounded time-index reads from a catalog-resolved PostgreSQL relation."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.runtime_data_sources import RuntimeDataSource
from api.backend.integrations.sqlite_connection import configure_cursor


class TimeIndexQueryError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise TimeIndexQueryError("invalid_time_index_identity")
    return value


def _value(value: object) -> object:
    if isinstance(value, UUID):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        raise TimeIndexQueryError("invalid_dimension_value")
    if isinstance(value, str):
        if len(value) > 1024:
            raise TimeIndexQueryError("invalid_dimension_value")
        return value
    if isinstance(value, (bool, int, float, Decimal, date, datetime)):
        return value
    raise TimeIndexQueryError("invalid_dimension_value")


def _date(value: object) -> datetime:
    try:
        if isinstance(value, datetime):
            result = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            result = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, str):
            from api.backend.contracts.values import utc_timestamp
            result = utc_timestamp(value)
        else:
            raise ValueError
    except (OverflowError, ValueError, OSError) as exc:
        raise TimeIndexQueryError("invalid_time_bound") from exc
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _selection(
    *,
    time_name: str,
    dimensions: tuple[str, ...],
    start_date: object | None,
    end_date: object | None,
    great_or_equal: bool,
    less_or_equal: bool,
    dimension_filters: Mapping[str, Sequence[object]] | None,
    index_coordinates: Sequence[Mapping[str, object]] | None,
    dimension_range_map: Sequence[Mapping[str, object]] | None,
) -> tuple[sql.Composable, list[object]]:
    parts: list[sql.Composable] = []
    params: list[object] = []
    if start_date is not None:
        parts.append(
            sql.SQL("{} {} %s").format(
                sql.Identifier(time_name), sql.SQL(">=" if great_or_equal else ">")
            )
        )
        params.append(_date(start_date))
    if end_date is not None:
        parts.append(
            sql.SQL("{} {} %s").format(
                sql.Identifier(time_name), sql.SQL("<=" if less_or_equal else "<")
            )
        )
        params.append(_date(end_date))
    filters = dimension_filters or {}
    if not isinstance(filters, Mapping) or not set(filters) <= set(dimensions):
        raise TimeIndexQueryError("invalid_dimension_filter")
    for name, values in filters.items():
        if (
            not isinstance(values, Sequence)
            or isinstance(values, (str, bytes, bytearray))
            or len(values) > 100
        ):
            raise TimeIndexQueryError("invalid_dimension_filter")
        if not values:
            continue
        parts.append(
            sql.SQL("{} IN ({})").format(
                sql.Identifier(name), sql.SQL(", ").join(sql.Placeholder() for _ in values)
            )
        )
        params.extend(_value(item) for item in values)

    def coordinate(item: Mapping[str, object]) -> tuple[sql.Composable, list[object]]:
        if not isinstance(item, Mapping) or set(item) != set(dimensions):
            raise TimeIndexQueryError("invalid_index_coordinate")
        clauses = [sql.SQL("{} = %s").format(sql.Identifier(name)) for name in dimensions]
        return sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("TRUE"), [
            _value(item[name]) for name in dimensions
        ]

    coordinates = index_coordinates or ()
    if not isinstance(coordinates, Sequence) or len(coordinates) > 100:
        raise TimeIndexQueryError("invalid_index_coordinate")
    if coordinates:
        clauses = []
        for item in coordinates:
            clause, values = coordinate(item)
            clauses.append(sql.SQL("({})").format(clause))
            params.extend(values)
        parts.append(sql.SQL("({})").format(sql.SQL(" OR ").join(clauses)))

    ranges = dimension_range_map or ()
    if not isinstance(ranges, Sequence) or len(ranges) > 100:
        raise TimeIndexQueryError("invalid_dimension_range")
    if ranges:
        clauses = []
        for item in ranges:
            if not isinstance(item, Mapping):
                raise TimeIndexQueryError("invalid_dimension_range")
            raw_coordinate = item.get("coordinate")
            if raw_coordinate is None:
                raw_coordinate = {name: item[name] for name in dimensions if name in item}
            clause, values = coordinate(raw_coordinate)
            conditions = [clause]
            params.extend(values)
            for field, allowed, default in (
                ("start_date", {">", ">="}, ">="),
                ("end_date", {"<", "<="}, "<="),
            ):
                if item.get(field) is None:
                    continue
                operand = item.get(f"{field}_operand", default)
                if operand not in allowed:
                    raise TimeIndexQueryError("invalid_dimension_range")
                conditions.append(
                    sql.SQL("{} {} %s").format(sql.Identifier(time_name), sql.SQL(operand))
                )
                params.append(_date(item[field]))
            clauses.append(sql.SQL("({})").format(sql.SQL(" AND ").join(conditions)))
        parts.append(sql.SQL("({})").format(sql.SQL(" OR ").join(clauses)))
    if len(params) > 1000:
        raise TimeIndexQueryError("too_many_dimension_values")
    return (
        sql.SQL(" WHERE ") + sql.SQL(" AND ").join(parts) if parts else sql.SQL(""),
        params,
    )


def fetch_postgresql_time_index_query(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    start_date: object | None = None,
    end_date: object | None = None,
    great_or_equal: bool = True,
    less_or_equal: bool = True,
    dimension_filters: Mapping[str, Sequence[object]] | None = None,
    index_coordinates: Sequence[Mapping[str, object]] | None = None,
    dimension_range_map: Sequence[Mapping[str, object]] | None = None,
    columns: Sequence[str] | None = None,
    limit: int = 500,
    offset: int = 0,
    latest: bool = False,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Return a page or the latest row for each selected index coordinate."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 14_000:
        raise TimeIndexQueryError("invalid_range_limit")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
        raise TimeIndexQueryError("invalid_range_offset")
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    known_columns = {_identifier(name) for name in allowed_columns}
    if known_columns and (time_name not in known_columns or not set(dimensions) <= known_columns):
        raise TimeIndexQueryError("invalid_time_index_identity")
    requested = None
    if columns is None or latest:
        projection = sql.SQL("*")
    else:
        requested = tuple(dict.fromkeys((time_name, *dimensions, *columns)))
        if len(requested) > 128 or (known_columns and not set(requested) <= known_columns):
            raise TimeIndexQueryError("invalid_range_columns")
        projection = sql.SQL(", ").join(sql.Identifier(name) for name in requested)
    where_sql, params = _selection(
        time_name=time_name,
        dimensions=dimensions,
        start_date=start_date,
        end_date=end_date,
        great_or_equal=great_or_equal,
        less_or_equal=less_or_equal,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
    )
    relation = sql.Identifier(schema, table_name)
    rank_name = "_mt_rank"
    while rank_name in known_columns:
        rank_name += "_"
    if latest and dimensions:
        dimension_sql = sql.SQL(", ").join(sql.Identifier(name) for name in dimensions)
        statement = sql.SQL(
            "SELECT {projection} FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {dims} "
            "ORDER BY {time_name} DESC) AS {rank} FROM {relation}{where}) AS _mt_latest "
            "WHERE {rank} = 1 ORDER BY {dims} LIMIT %s"
        ).format(
            dims=dimension_sql, projection=projection, relation=relation, rank=sql.Identifier(rank_name),
            where=where_sql, time_name=sql.Identifier(time_name),
        )
        params.append(10_001)
    elif latest:
        statement = sql.SQL(
            "SELECT {projection} FROM {relation}{where} ORDER BY {time_name} DESC LIMIT 1"
        ).format(
            projection=projection, relation=relation, where=where_sql,
            time_name=sql.Identifier(time_name),
        )
    else:
        ordering = sql.SQL(", ").join(
            sql.Identifier(name) for name in (time_name, *dimensions)
        )
        statement = sql.SQL(
            "SELECT {projection} FROM {relation}{where} ORDER BY {ordering} "
            "LIMIT %s OFFSET %s"
        ).format(
            projection=projection, relation=relation, where=where_sql,
            ordering=ordering,
        )
        params.extend((limit + 1, offset))
    source.capabilities.require_operation(
        operation="time_index_query", access="read", capability="supports_time_indexed_fetch"
    )
    with open_postgresql_connection(source, access="read", operation="time_index_query") as conn:
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=True, statement_timeout_ms=30000)
                cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(relation))
                physical_columns = {item.name for item in cursor.description}
                if time_name not in physical_columns or not set(dimensions) <= physical_columns:
                    raise TimeIndexQueryError("invalid_time_index_identity")
                if requested is not None and not set(requested) <= physical_columns:
                    raise TimeIndexQueryError("invalid_range_columns")
                cursor.execute(statement, params)
                fetched = cursor.fetchall()
            conn.rollback()
        except (*DATABASE_ERRORS, TimeIndexQueryError) as exc:
            try:
                conn.rollback()
            except DATABASE_ERRORS:
                pass
            if isinstance(exc, DATABASE_ERRORS):
                raise TimeIndexQueryError("physical_time_index_query_failed") from None
            raise
    if latest:
        if len(fetched) > 10_000:
            raise TimeIndexQueryError("too_many_index_coordinates")
        return [{key: value for key, value in dict(row).items() if not dimensions or key != rank_name} for row in fetched]
    rows = [dict(row) for row in fetched[:limit]]
    return {
        "results": rows,
        "limit": limit,
        "offset": offset,
        "returned_count": len(rows),
        "next_offset": offset + limit if len(fetched) > limit else None,
    }
