"""Bounded chunk insert for one catalog-resolved time-index relation."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json

from metatables.api.backend.backends.adapters.postgresql_connection import (
    DATABASE_ERRORS,
    open_postgresql_connection,
)
from metatables.api.backend.backends.adapters.postgresql_time_index_queries import _identifier
from metatables.api.backend.backends.adapters.postgresql_time_index_stats import (
    rebuild_index_statistics,
)
from metatables.api.backend.backends.adapters.sqlite_connection import insert_rows, lock_relation
from metatables.api.backend.backends.adapters.table_cursor import table_cursor
from metatables.api.backend.backends.constraint_violations import (
    postgresql_violation,
    sqlite_reference_violation,
    sqlite_violation,
)
from metatables.api.backend.backends.contracts import (
    TimeIndexWriteError,
    TimeIndexWriteFailed,
    TimeIndexWriteOutcomeUnknown,
    TimeIndexWriteSnapshot,
)
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource


def _adapt(value: object) -> object:
    if isinstance(value, (dict, list)):
        return Json(value)
    return value


def _constraint_violation(exc, cursor, table, records):
    """The constraint that refused the insert, or None for any other failure (#157)."""
    if isinstance(exc, sqlite3.IntegrityError):
        violation = sqlite_violation(exc)
        if violation is not None and violation.kind == "foreign_key":
            try:
                violation = sqlite_reference_violation(cursor.connection.raw, table, records, violation)
            except sqlite3.Error:
                pass  # The kind is still known; the value stays unknown.
        return violation
    if isinstance(exc, psycopg2.IntegrityError):
        return postgresql_violation(exc)
    return None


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
    column_types: Mapping[str, str] | None = None,
) -> TimeIndexWriteSnapshot:
    """Delete overlapping coordinate intervals then insert, in one physical transaction.

    Only catalog-derived identifiers are interpolated. A DB error never exposes
    a relation name, SQL text, or connection material to the caller. A row a
    constraint refuses answers the constraint, its columns and the caller's own
    value that broke it (``TimeIndexConstraintError``). Any other DB error answers
    the step that failed and a safe cause (``TimeIndexWriteFailed``).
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
    from metatables.api.backend.contracts.values import utc_timestamp
    records = [{**record, time_name: utc_timestamp(record[time_name])} for record in records]
    relation = sql.Identifier(schema, table_name)
    values = [tuple(_adapt(record[name]) for name in columns) for record in records]
    with open_postgresql_connection(source, access="write", operation="dynamic_table_insert") as conn:
        step = "prepare"
        try:
            with table_cursor(conn, writable=True,
                                        timeout=45000) as cursor:
                step = "lock"
                lock_relation(cursor, relation)
                step = "prepare"
                cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(relation))
                physical_columns = {item.name for item in cursor.description}
                if not {time_name, *dimensions, *columns} <= physical_columns:
                    raise TimeIndexWriteError("invalid_time_index_columns")
                if overwrite:
                    step = "replace"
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
                step = "insert"
                statement = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
                    relation, sql.SQL(", ").join(sql.Identifier(name) for name in columns)
                )
                try:
                    for start in range(0, len(values), 1000):
                        insert_rows(cursor, statement, values[start:start + 1000])
                except DATABASE_ERRORS as exc:
                    violation = _constraint_violation(exc, cursor, physical_table_name, records)
                    if violation is None:
                        raise
                    raise violation from exc
                step = "statistics"
                stats = rebuild_index_statistics(
                    cursor, relation, time_name, dimensions, error=TimeIndexWriteError,
                    column_types=column_types,
                )
        except (*DATABASE_ERRORS, TimeIndexWriteError) as exc:
            try:
                conn.rollback()
            except DATABASE_ERRORS:
                pass
            if isinstance(exc, DATABASE_ERRORS):
                raise TimeIndexWriteFailed.from_error(step, exc) from exc
            raise
        try:
            conn.commit()
        except DATABASE_ERRORS as error:
            raise TimeIndexWriteOutcomeUnknown() from error
    return TimeIndexWriteSnapshot(inserted_count=len(records), multi_index_stats=stats)
