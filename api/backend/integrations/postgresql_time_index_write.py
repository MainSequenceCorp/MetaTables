"""Bounded chunk insert for one catalog-resolved time-index relation."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from psycopg2 import sql
from psycopg2.extras import Json, RealDictCursor

from api.backend.integrations.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from api.backend.integrations.postgresql_time_index_queries import _identifier
from api.backend.integrations.runtime_data_sources import RuntimeDataSource
from api.backend.integrations.sqlite_connection import configure_cursor, insert_rows, lock_relation


class TimeIndexWriteError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class TimeIndexWriteOutcomeUnknown(TimeIndexWriteError):
    def __init__(self):
        super().__init__("time_index_write_outcome_unknown")


@dataclass(frozen=True)
class TimeIndexWriteSnapshot:
    inserted_count: int
    multi_index_stats: dict[str, Any]


def _timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TimeIndexWriteError("invalid_physical_time_index")


def _adapt(value: object) -> object:
    if isinstance(value, (dict, list)):
        return Json(value)
    return value


def write_postgresql_time_index_chunk(
    *,
    source: RuntimeDataSource,
    physical_schema: str | None,
    physical_table_name: str,
    time_index_name: str,
    identity_dimensions: Sequence[str],
    allowed_columns: Sequence[str],
    records: Sequence[Mapping[str, object]],
    overwrite: bool,
) -> TimeIndexWriteSnapshot:
    """Delete overlapping coordinate intervals then insert, in one physical transaction.

    Only catalog-derived identifiers are interpolated. A DB error never exposes
    a relation name, row value, SQL text, or connection material to the caller.
    """
    if type(overwrite) is not bool or not 1 <= len(records) <= 10_000:
        raise TimeIndexWriteError("invalid_time_index_chunk")
    schema = _identifier(physical_schema or source.connection.default_schema)
    table_name = _identifier(physical_table_name)
    time_name = _identifier(time_index_name)
    dimensions = tuple(_identifier(name) for name in identity_dimensions)
    known = {_identifier(name) for name in allowed_columns}
    if (
        len(dimensions) > 8 or len(set(dimensions)) != len(dimensions)
        or (known and (time_name not in known or not set(dimensions) <= known))
    ):
        raise TimeIndexWriteError("invalid_time_index_identity")
    first = records[0]
    if not isinstance(first, Mapping):
        raise TimeIndexWriteError("invalid_time_index_chunk")
    columns = tuple(first)
    if (
        not columns or len(columns) > 128 or len(set(columns)) != len(columns)
        or (known and not set(columns) <= known)
        or not {time_name, *dimensions} <= set(columns)
    ):
        raise TimeIndexWriteError("invalid_time_index_columns")
    for record in records:
        if not isinstance(record, Mapping) or set(record) != set(columns):
            raise TimeIndexWriteError("invalid_time_index_columns")
        if record[time_name] is None or any(record[name] is None for name in dimensions):
            raise TimeIndexWriteError("invalid_time_index_identity")
        for name in dimensions:
            value = record[name]
            if isinstance(value, (dict, list)) or (
                isinstance(value, float) and not math.isfinite(value)
            ):
                raise TimeIndexWriteError("invalid_time_index_identity")
    from api.backend.contracts.values import utc_timestamp
    records = [{**record, time_name: utc_timestamp(record[time_name])} for record in records]
    source.capabilities.require_operation(
        operation="dynamic_table_insert", access="write", capability="supports_dynamic_tables"
    )
    relation = sql.Identifier(schema, table_name)
    values = [tuple(_adapt(record[name]) for name in columns) for record in records]
    with open_postgresql_connection(source, access="write", operation="dynamic_table_insert") as conn:
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                configure_cursor(cursor, readonly=False, statement_timeout_ms=45000)
                lock_relation(cursor, relation)
                cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(relation))
                physical_columns = {item.name for item in cursor.description}
                if not {time_name, *dimensions, *columns} <= physical_columns:
                    raise TimeIndexWriteError("invalid_time_index_columns")
                if overwrite:
                    groups: dict[tuple[object, ...], tuple[object, object]] = {}
                    for record in records:
                        coordinate = tuple(record[name] for name in dimensions)
                        moment = record[time_name]
                        try:
                            low, high = groups.get(coordinate, (moment, moment))
                            groups[coordinate] = (min(low, moment), max(high, moment))
                        except TypeError as exc:
                            raise TimeIndexWriteError("invalid_time_index_timestamp") from exc
                    for coordinate, (low, high) in groups.items():
                        predicates = [
                            sql.SQL("{} = %s").format(sql.Identifier(name))
                            for name in dimensions
                        ]
                        predicates.extend((
                            sql.SQL("{} >= %s").format(sql.Identifier(time_name)),
                            sql.SQL("{} <= %s").format(sql.Identifier(time_name)),
                        ))
                        cursor.execute(
                            sql.SQL("DELETE FROM {} WHERE {}").format(
                                relation, sql.SQL(" AND ").join(predicates)
                            ),
                            (*coordinate, low, high),
                        )
                statement = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
                    relation, sql.SQL(", ").join(sql.Identifier(name) for name in columns)
                )
                for start in range(0, len(values), 1000):
                    insert_rows(cursor, statement, values[start:start + 1000])
                cursor.execute(
                    sql.SQL("SELECT MIN({time}) AS low, MAX({time}) AS high FROM {relation}").format(
                        time=sql.Identifier(time_name), relation=relation
                    )
                )
                extrema = cursor.fetchone() or {}
                low = _timestamp(extrema.get("low"))
                high = _timestamp(extrema.get("high"))
                progress: dict[str, Any] = {}
                minimum: dict[str, Any] = {}
                if dimensions and high is not None:
                    names = sql.SQL(", ").join(sql.Identifier(name) for name in dimensions)
                    cursor.execute(
                        sql.SQL(
                            "SELECT {names}, MIN({time}) AS low, MAX({time}) AS high "
                            "FROM {relation} GROUP BY {names} LIMIT 10001"
                        ).format(names=names, time=sql.Identifier(time_name), relation=relation)
                    )
                    rows = cursor.fetchall()
                    if len(rows) > 10_000:
                        raise TimeIndexWriteError("too_many_index_coordinates")
                    for row in rows:
                        upper, lower = progress, minimum
                        for name in dimensions[:-1]:
                            upper = upper.setdefault(str(row[name]), {})
                            lower = lower.setdefault(str(row[name]), {})
                        key = str(row[dimensions[-1]])
                        upper[key] = _timestamp(row["high"])
                        lower[key] = _timestamp(row["low"])
                stats = {
                    "_GLOBAL_": {"min": low, "max": high},
                    "index_progress": progress,
                    "index_min": minimum,
                }
        except (*DATABASE_ERRORS, TimeIndexWriteError) as exc:
            try:
                conn.rollback()
            except DATABASE_ERRORS:
                pass
            if isinstance(exc, DATABASE_ERRORS):
                raise TimeIndexWriteError("physical_time_index_write_failed") from None
            raise
        try:
            conn.commit()
        except DATABASE_ERRORS:
            raise TimeIndexWriteOutcomeUnknown() from None
    return TimeIndexWriteSnapshot(inserted_count=len(records), multi_index_stats=stats)
