"""Transactional suffix deletion and authoritative time-index statistics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.postgresql_time_index_queries import (
    TimeIndexQueryError,
    _identifier,
    _selection,
)
from api.backend.integrations.runtime_data_sources import RuntimeDataSource
from api.backend.integrations.sqlite_connection import configure_cursor, lock_relation


class TimeIndexDeleteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TimeIndexDeleteOutcomeUnknown(TimeIndexDeleteError):
    def __init__(self):
        super().__init__("time_index_delete_outcome_unknown")


@dataclass(frozen=True)
class TimeIndexDeleteSnapshot:
    deleted_count: int
    table_empty: bool
    multi_index_stats: dict[str, Any] | None


def _timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TimeIndexDeleteError("invalid_physical_time_index")


def delete_postgresql_time_index_tail(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    after_date: object | None,
    dimension_filters: Mapping[str, Sequence[object]] | None,
    index_coordinates: Sequence[Mapping[str, object]] | None,
    dimension_range_map: Sequence[Mapping[str, object]] | None,
) -> TimeIndexDeleteSnapshot:
    """Delete the selected suffix and rebuild stats before physical commit."""
    scoped = any(dimension_filters.values()) if dimension_filters else False
    scoped = scoped or bool(index_coordinates) or bool(dimension_range_map)
    if after_date is None and not scoped:
        raise TimeIndexDeleteError("after_date_or_dimension_scope_required")
    if scoped and not identity_dimensions:
        raise TimeIndexDeleteError("dimension_scope_requires_multi_index")
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    where, params = _selection(
        time_name=time_name,
        dimensions=dimensions,
        start_date=after_date,
        end_date=None,
        great_or_equal=True,
        less_or_equal=True,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
    )
    if not params:
        raise TimeIndexDeleteError("delete_scope_required")
    source.capabilities.require_operation(
        operation="time_index_delete_after_date",
        access="write",
        capability="supports_dynamic_tables",
    )
    relation = sql.Identifier(schema, table_name)
    with open_postgresql_connection(
        source, access="write", operation="time_index_delete_after_date"
    ) as conn:
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=False, statement_timeout_ms=45000)
                lock_relation(cursor, relation)
                cursor.execute(
                    sql.SQL("DELETE FROM {}{}").format(relation, where), params
                )
                deleted_count = max(cursor.rowcount or 0, 0)
                cursor.execute(
                    sql.SQL("SELECT MIN({time}) AS low, MAX({time}) AS high FROM {relation}").format(
                        time=sql.Identifier(time_name), relation=relation
                    )
                )
                extrema = cursor.fetchone() or {}
                low, high = _timestamp(extrema.get("low")), _timestamp(extrema.get("high"))
                progress: dict[str, Any] = {}
                minimum: dict[str, Any] = {}
                if high is not None and dimensions:
                    names = sql.SQL(", ").join(sql.Identifier(name) for name in dimensions)
                    cursor.execute(
                        sql.SQL(
                            "SELECT {names}, MIN({time}) AS low, MAX({time}) AS high "
                            "FROM {relation} GROUP BY {names} LIMIT 10001"
                        ).format(names=names, time=sql.Identifier(time_name), relation=relation)
                    )
                    rows = cursor.fetchall()
                    if len(rows) > 10_000:
                        raise TimeIndexDeleteError("too_many_index_coordinates")
                    for row in rows:
                        upper, lower = progress, minimum
                        for name in dimensions[:-1]:
                            upper = upper.setdefault(str(row[name]), {})
                            lower = lower.setdefault(str(row[name]), {})
                        key = str(row[dimensions[-1]])
                        upper[key] = _timestamp(row["high"])
                        lower[key] = _timestamp(row["low"])
                stats = (
                    {"_GLOBAL_": {"min": low, "max": high},
                     "index_progress": progress, "index_min": minimum}
                    if high is not None else None
                )
        except (*DATABASE_ERRORS, TimeIndexDeleteError, TimeIndexQueryError) as exc:
            try:
                conn.rollback()
            except DATABASE_ERRORS:
                pass
            if isinstance(exc, DATABASE_ERRORS):
                raise TimeIndexDeleteError("physical_time_index_delete_failed") from None
            raise
        try:
            conn.commit()
        except DATABASE_ERRORS:
            raise TimeIndexDeleteOutcomeUnknown() from None
    return TimeIndexDeleteSnapshot(
        deleted_count=deleted_count,
        table_empty=high is None,
        multi_index_stats=stats,
    )
