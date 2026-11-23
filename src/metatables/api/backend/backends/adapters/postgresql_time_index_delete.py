"""Transactional suffix deletion and authoritative time-index statistics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from psycopg2 import sql

from metatables.api.backend.backends.adapters.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from metatables.api.backend.backends.adapters.postgresql_time_index_queries import (
    TimeIndexQueryError,
    _identifier,
    _selection,
)
from metatables.api.backend.backends.adapters.postgresql_time_index_stats import (
    rebuild_index_statistics,
)
from metatables.api.backend.backends.adapters.sqlite_connection import lock_relation
from metatables.api.backend.backends.adapters.table_cursor import table_cursor
from metatables.api.backend.backends.contracts import (
    TimeIndexDeleteError,
    TimeIndexDeleteOutcomeUnknown,
    TimeIndexDeleteSnapshot,
)
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource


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
    column_types: Mapping[str, str] | None = None,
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
    relation = sql.Identifier(schema, table_name)
    with open_postgresql_connection(
        source, access="write", operation="time_index_delete_after_date"
    ) as conn:
        try:
            with table_cursor(conn, writable=True,
                                        timeout=45000) as cursor:
                lock_relation(cursor, relation)
                cursor.execute(
                    sql.SQL("DELETE FROM {}{}").format(relation, where), params
                )
                deleted_count = max(cursor.rowcount or 0, 0)
                stats = rebuild_index_statistics(
                    cursor, relation, time_name, dimensions, error=TimeIndexDeleteError,
                    column_types=column_types,
                )
                high = stats["_GLOBAL_"]["max"]
        except (*DATABASE_ERRORS, TimeIndexDeleteError, TimeIndexQueryError) as exc:
            try:
                conn.rollback()
            except DATABASE_ERRORS:
                pass
            if isinstance(exc, DATABASE_ERRORS):
                raise TimeIndexDeleteError("physical_time_index_delete_failed") from exc
            raise
        try:
            conn.commit()
        except DATABASE_ERRORS as error:
            raise TimeIndexDeleteOutcomeUnknown() from error
    return TimeIndexDeleteSnapshot(
        deleted_count=deleted_count,
        table_empty=high is None,
        multi_index_stats=stats if high is not None else None,
    )
