"""Local backend port of Connections postgresql operations.

These helpers are internal. HTTP callers must authorize catalog scope and resolve
the selected DataSource and its storage access mode before calling them.
"""

import csv
import datetime
import itertools
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha1
from io import StringIO
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import numpy as np
import pandas as pd
import psycopg2
import structlog
from psycopg2 import errorcodes, sql
from psycopg2.extras import Json, RealDictCursor, execute_values
from tqdm import tqdm

from metatables.contracts.statistics_keys import statistics_key

from .temporal import (
    normalize_temporal_dataframe_columns,
    serialize_temporal_dataframe_columns_for_copy,
)
from .validation import DatabaseValidationError as ValidationError

logger = structlog.get_logger()


DTYPES_MAP_TO_POSTGRES: dict[str, str] = {
    "float": "DOUBLE PRECISION",
    "float64": "DOUBLE PRECISION",
    "float32": "REAL",
    "double": "DOUBLE PRECISION",
    "real": "REAL",
    "int": "BIGINT",
    "int64": "BIGINT",
    "int32": "INTEGER",
    "int16": "SMALLINT",
    "int8": "SMALLINT",
    "uint64": "NUMERIC(20, 0)",
    "uint32": "BIGINT",
    "uint16": "INTEGER",
    "uint8": "SMALLINT",
    "category": "BIGINT",
    "date": "DATE",
    "datetime.date": "DATE",
    "datetime": "TIMESTAMP WITH TIME ZONE",
    "datetime.datetime": "TIMESTAMP WITH TIME ZONE",
    "datetime64[ns, UTC]": "TIMESTAMP WITH TIME ZONE",
    "datetime64[ns, utc]": "TIMESTAMP WITH TIME ZONE",
    "timestamp with time zone": "TIMESTAMP WITH TIME ZONE",
    "object": "TEXT",
    "string": "TEXT",
    "str": "TEXT",
    "text": "TEXT",
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "decimal": "NUMERIC(32, 18)",
    "numeric": "NUMERIC(32, 18)",
    "uuid": "UUID",
    "json": "JSONB",
    "jsonb": "JSONB",
}


class UnsupportedColumnTypeError(ValueError):
    def __init__(self, column_name: str, column_type: str):
        self.column_name = column_name
        self.column_type = column_type
        super().__init__(
            f"Unsupported column type '{column_type}' for column '{column_name}'."
        )


def str_to_datetime(string_date: Union[str, datetime.datetime]):
    if isinstance(string_date, str):
        if "+" in string_date:
            string_date = datetime.datetime.fromisoformat(
                string_date.replace("T", " ")
            ).replace(tzinfo=datetime.timezone.utc)
        else:
            string_date = datetime.datetime.strptime(
                string_date, "%Y-%m-%dT%H:%M:%S.%fZ"
            ).replace(tzinfo=datetime.timezone.utc)
    return string_date


def _quote_pg_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _default_postgresql_schema(schema_name: Optional[str]) -> str:
    return str(schema_name or "").strip() or "public"


def _postgres_type_for_column(
    column_types_by_name: Optional[Mapping[str, Any]],
    column_name: str,
) -> Optional[str]:
    if not column_types_by_name:
        return None

    column_dtype = column_types_by_name.get(column_name)
    if column_dtype is None:
        return None

    normalized_type = str(column_dtype).strip().lower()
    postgres_type = DTYPES_MAP_TO_POSTGRES.get(normalized_type)
    if postgres_type:
        return postgres_type

    if normalized_type.startswith("datetime64[") and "utc" in normalized_type:
        return "TIMESTAMP WITH TIME ZONE"

    return None


def _is_null_copy_value(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _json_copy_value(value: Any) -> Any:
    if _is_null_copy_value(value):
        return None

    if isinstance(value, str):
        stripped_value = value.strip()
        if not stripped_value:
            return json.dumps(value)
        try:
            json.loads(stripped_value)
        except json.JSONDecodeError:
            return json.dumps(value)
        return value

    return json.dumps(value, default=str, separators=(",", ":"))


def _is_json_like_copy_value(value: Any) -> bool:
    if _is_null_copy_value(value):
        return False
    return isinstance(value, (dict, list))


def _serialize_json_columns_for_copy(
    serialized_data_frame: pd.DataFrame,
    column_types_by_name: Optional[Mapping[str, Any]],
) -> pd.DataFrame:
    json_columns = {
        column_name
        for column_name, column_dtype in (column_types_by_name or {}).items()
        if str(column_dtype or "").strip().lower() in {"json", "jsonb"}
        and column_name in serialized_data_frame.columns
    }
    json_like_columns = {
        column_name
        for column_name in serialized_data_frame.columns
        if column_name not in json_columns
        and serialized_data_frame[column_name].map(_is_json_like_copy_value).any()
    }
    columns_to_serialize = json_columns | json_like_columns
    if not columns_to_serialize:
        return serialized_data_frame

    copy_frame = serialized_data_frame.copy()
    for column_name in columns_to_serialize:
        copy_frame[column_name] = copy_frame[column_name].map(_json_copy_value)
    return copy_frame


def _typed_delete_value_ref(
    *,
    value_column_name: str,
    dtype_column_name: str,
    column_types_by_name: Optional[Mapping[str, Any]],
) -> str:
    value_ref = f'd.{_quote_pg_identifier(value_column_name)}'
    postgres_type = _postgres_type_for_column(column_types_by_name, dtype_column_name)
    if postgres_type is None:
        return value_ref
    return f"CAST({value_ref} AS {postgres_type})"


def direct_table_update(
    table_name,
    serialized_data_frame: pd.DataFrame,
    overwrite: bool,
    grouped_dates,
    time_index_name: str,
    index_names: list,
    table_is_empty: bool,
    time_series_orm_db_connection: Union[str, None] = None,
    use_chunks: bool = True,
    num_threads: int = 4,
    column_types_by_name: Optional[Mapping[str, Any]] = None,
    schema_name: Optional[str] = None,
):
    """Update a PostgreSQL table with a DataFrame via delete-and-copy."""

    schema_name = _default_postgresql_schema(schema_name)
    serialized_data_frame = normalize_temporal_dataframe_columns(
        serialized_data_frame,
        column_types_by_name,
    )
    copy_data_frame = serialize_temporal_dataframe_columns_for_copy(
        serialized_data_frame,
        column_types_by_name,
    )
    copy_data_frame = _serialize_json_columns_for_copy(
        copy_data_frame,
        column_types_by_name,
    )
    columns = copy_data_frame.columns.tolist()
    insertion_start_time = time.time()
    time_index_name, *_ = index_names

    if overwrite and not table_is_empty:
        with closing(psycopg2.connect(time_series_orm_db_connection, connect_timeout=60)) as conn, conn:
            try:
                with conn.cursor() as cur:
                    if len(index_names) > 1:
                        grouped_dates = grouped_dates.rename(
                            columns={"min": "start_time", "max": "end_time"}
                        ).reset_index()
                        key_cols = index_names[1:]
                        time_cols = ["start_time", "end_time"]
                        delete_cols = key_cols + time_cols
                        records = [
                            tuple(getattr(row, col) for col in delete_cols)
                            for row in grouped_dates.itertuples(index=False)
                        ]

                        cols_list = ", ".join(
                            _quote_pg_identifier(c) for c in delete_cols
                        )

                        def typed_key_ref(column_name: str) -> str:
                            return _typed_delete_value_ref(
                                value_column_name=column_name,
                                dtype_column_name=column_name,
                                column_types_by_name=column_types_by_name,
                            )

                        join_clauses = "  AND ".join(
                            (
                                f"t.{_quote_pg_identifier(col)} = "
                                f"{typed_key_ref(col)}"
                            )
                            for col in key_cols
                        )
                        start_time_ref = _typed_delete_value_ref(
                            value_column_name="start_time",
                            dtype_column_name=time_index_name,
                            column_types_by_name=column_types_by_name,
                        )
                        end_time_ref = _typed_delete_value_ref(
                            value_column_name="end_time",
                            dtype_column_name=time_index_name,
                            column_types_by_name=column_types_by_name,
                        )
                        time_clause = (
                            f"  AND t.{_quote_pg_identifier(time_index_name)} >= "
                            f"{start_time_ref}\n"
                            f"  AND t.{_quote_pg_identifier(time_index_name)} <= "
                            f"{end_time_ref}"
                        )
                        table_identifier = sql.Identifier(*([schema_name] if schema_name else []), table_name).as_string(conn)
                        delete_sql = f"""
                        WITH to_delete ({cols_list}) AS (
                          VALUES %s
                        )
                        DELETE FROM {table_identifier} AS t
                        USING to_delete AS d
                        WHERE
                          {join_clauses}
                        {time_clause}
                        ;
                        """
                        execute_values(cur, delete_sql, records)
                        conn.commit()
                    else:
                        min_d = serialized_data_frame[time_index_name].min()
                        max_d = serialized_data_frame[time_index_name].max()
                        delete_query = sql.SQL(
                            "DELETE FROM {} WHERE {} >= %s AND {} <= %s;"
                        ).format(
                            sql.Identifier(*([schema_name] if schema_name else []), table_name),
                            sql.Identifier(time_index_name),
                            sql.Identifier(time_index_name),
                        )
                        cur.execute(delete_query, (min_d, max_d))
                conn.commit()
            except Exception as exc:
                if conn and not conn.closed:
                    try:
                        conn.rollback()
                    except Exception as rollback_err:
                        logger.warning("database_rollback_failed", error_type=type(rollback_err).__name__, exc_info=True)
                logger.error("database_operation_failed", error_type=type(exc).__name__, exc_info=exc)
                raise

    if use_chunks:
        raise Exception("Not implemented Chunk insertion")
        total_rows = len(serialized_data_frame)
        num_threads = min(num_threads, total_rows)
        chunk_size = int(np.ceil(total_rows / num_threads))

        def get_dataframe_chunks(df, chunk_size):
            for start_row in range(0, df.shape[0], chunk_size):
                yield df.iloc[start_row:start_row + chunk_size]

        total_chunks = int(np.ceil(total_rows / chunk_size))

        def insert_chunk(chunk_df):
            try:
                with closing(psycopg2.connect(
                    time_series_orm_db_connection,
                    connect_timeout=60,
                )) as conn, conn:
                    with conn.cursor() as cur:
                        buffer_size = 10000
                        copy_chunk_df = serialize_temporal_dataframe_columns_for_copy(
                            chunk_df,
                            column_types_by_name,
                        )
                        copy_chunk_df = _serialize_json_columns_for_copy(
                            copy_chunk_df,
                            column_types_by_name,
                        )
                        data_generator = copy_chunk_df.itertuples(index=False, name=None)
                        total_records = len(copy_chunk_df)
                        with tqdm(
                            total=total_records,
                            desc="Inserting records",
                            leave=False,
                        ) as pbar:
                            while True:
                                batch = list(
                                    itertools.islice(data_generator, buffer_size)
                                )
                                if not batch:
                                    break

                                output = StringIO()
                                writer = csv.writer(output)
                                writer.writerows(batch)
                                output.seek(0)

                                copy_query = sql.SQL(
                                    "COPY {} ({}) FROM STDIN WITH CSV"
                                ).format(
                                    sql.Identifier(*([schema_name] if schema_name else []), table_name),
                                    sql.SQL(", ").join(
                                        sql.Identifier(column) for column in columns
                                    ),
                                ).as_string(conn)
                                cur.copy_expert(copy_query, output)
                                pbar.update(len(batch))
                    conn.commit()
            except Exception as exc:
                logger.error("database_operation_failed", error_type=type(exc).__name__, exc_info=exc)
                raise

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            list(
                tqdm(
                    executor.map(
                        insert_chunk,
                        get_dataframe_chunks(serialized_data_frame, chunk_size),
                    ),
                    total=total_chunks,
                    desc="Processing chunks",
                )
            )
    else:
        try:
            with closing(psycopg2.connect(
                time_series_orm_db_connection,
                connect_timeout=60,
            )) as conn, conn:
                with conn.cursor() as cur:
                    buffer_size = 10000
                    data_generator = copy_data_frame.itertuples(
                        index=False,
                        name=None,
                    )
                    total_records = len(copy_data_frame)
                    with tqdm(total=total_records, desc="Inserting records") as pbar:
                        while True:
                            batch = list(itertools.islice(data_generator, buffer_size))
                            if not batch:
                                break

                            output = StringIO()
                            writer = csv.writer(output)
                            writer.writerows(batch)
                            output.seek(0)

                            copy_query = sql.SQL(
                                "COPY {} ({}) FROM STDIN WITH CSV"
                            ).format(
                                sql.Identifier(*([schema_name] if schema_name else []), table_name),
                                sql.SQL(", ").join(
                                    sql.Identifier(column) for column in columns
                                ),
                            ).as_string(conn)
                            cur.copy_expert(copy_query, output)
                            pbar.update(len(batch))
                conn.commit()
        except Exception as exc:
            logger.error("database_operation_failed", error_type=type(exc).__name__, exc_info=exc)
            raise

    logger.info(
        f"Insertion for {table_name} took {time.time() - insertion_start_time} seconds"
    )


def execute_query(connection_uri, query):
    try:
        with closing(psycopg2.connect(connection_uri)) as conn, conn:
            with conn.cursor() as cursor:
                cursor.execute(query)
                if cursor.description:
                    rows = cursor.fetchall()
                else:
                    rows = None
                conn.commit()
        return rows
    except Exception as exc:
        logger.error("database_operation_failed", error_type=type(exc).__name__, exc_info=exc)
        raise


def execute_query_as_df(connection_uri, query, params=None):
    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        with conn.cursor() as cursor:
            cursor.execute(query, params or [])
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
            df = pd.DataFrame(rows, columns=columns)
    return df


DB_USAGE_SNAPSHOT_TABLE = "db_usage_snapshots"


def _to_utc_timestamp(dt: datetime.datetime) -> pd.Timestamp:
    ts = pd.Timestamp(dt)
    if ts.tz is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _to_utc_datetime(dt: datetime.datetime) -> datetime.datetime:
    return _to_utc_timestamp(dt).to_pydatetime()


def get_database_usage_stats(
    connection_uri: str,
    date_start: datetime.datetime,
    date_end: datetime.datetime,
    database_name: Optional[str] = None,
    interval: Optional[str] = None,
) -> pd.DataFrame:
    parsed = urlparse(connection_uri)
    if not parsed.scheme:
        raise ValueError("Invalid connection_uri (missing scheme)")

    if interval is None:
        raise NotImplementedError("Keep your old implementation for non-bucket mode")

    start_ts = pd.Timestamp(date_start)
    end_ts = pd.Timestamp(date_end)
    start_ts = (
        start_ts.tz_localize("UTC")
        if start_ts.tz is None
        else start_ts.tz_convert("UTC")
    )
    end_ts = (
        end_ts.tz_localize("UTC")
        if end_ts.tz is None
        else end_ts.tz_convert("UTC")
    )
    if end_ts <= start_ts:
        return pd.DataFrame(
            columns=[
                "db_name",
                "usage_start_time",
                "usage_end_time",
                "total_exec_ms_delta",
                "total_calls_delta",
                "total_rows_delta",
                "counter_reset",
            ]
        )

    bucket_td = pd.to_timedelta(interval)

    if database_name:
        query = f"""
            WITH baseline AS (
                SELECT ts, db_name, total_exec_ms, total_calls, total_rows
                FROM {DB_USAGE_SNAPSHOT_TABLE}
                WHERE ts <= %s AND db_name = %s
                ORDER BY ts DESC
                LIMIT 1
            ),
            window_rows AS (
                SELECT ts, db_name, total_exec_ms, total_calls, total_rows
                FROM {DB_USAGE_SNAPSHOT_TABLE}
                WHERE ts > %s AND ts <= %s AND db_name = %s
                ORDER BY ts ASC
            )
            SELECT * FROM baseline
            UNION ALL
            SELECT * FROM window_rows
            ORDER BY ts ASC;
        """
        params = [
            start_ts.to_pydatetime(),
            database_name,
            start_ts.to_pydatetime(),
            end_ts.to_pydatetime(),
            database_name,
        ]
    else:
        query = f"""
            WITH baseline AS (
                SELECT DISTINCT ON (db_name)
                    ts, db_name, total_exec_ms, total_calls, total_rows
                FROM {DB_USAGE_SNAPSHOT_TABLE}
                WHERE ts <= %s
                ORDER BY db_name, ts DESC
            ),
            window_rows AS (
                SELECT ts, db_name, total_exec_ms, total_calls, total_rows
                FROM {DB_USAGE_SNAPSHOT_TABLE}
                WHERE ts > %s AND ts <= %s
            )
            SELECT * FROM baseline
            UNION ALL
            SELECT * FROM window_rows
            ORDER BY db_name ASC, ts ASC;
        """
        params = [
            start_ts.to_pydatetime(),
            start_ts.to_pydatetime(),
            end_ts.to_pydatetime(),
        ]

    conn = None
    try:
        conn = psycopg2.connect(connection_uri)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
    finally:
        if conn is not None:
            conn.close()

    if not rows:
        return pd.DataFrame(
            columns=[
                "db_name",
                "usage_start_time",
                "usage_end_time",
                "total_exec_ms_delta",
                "total_calls_delta",
                "total_rows_delta",
                "counter_reset",
            ]
        )

    df = pd.DataFrame(rows)
    df["ts"] = pd.to_datetime(df["ts"], utc=True)

    metrics = ["total_exec_ms", "total_calls", "total_rows"]
    out: list[dict[str, Any]] = []

    for db, group in df.groupby("db_name", sort=True):
        group = group.sort_values("ts")
        base = group[group["ts"] <= start_ts].tail(1)
        if base.empty:
            base_vals = {
                "total_exec_ms": 0.0,
                "total_calls": 0.0,
                "total_rows": 0.0,
            }
        else:
            base_vals = {metric: float(base.iloc[0][metric]) for metric in metrics}

        after = group[(group["ts"] > start_ts) & (group["ts"] <= end_ts)].copy()
        synth = pd.DataFrame([{"ts": start_ts, "db_name": db, **base_vals}])
        group_with_start = (
            pd.concat([synth, after], ignore_index=True)
            .sort_values("ts")
            .reset_index(drop=True)
        )

        if len(group_with_start) < 2:
            continue

        curr = group_with_start[metrics].astype(float)
        deltas = curr.diff().iloc[1:]
        curr_after = curr.iloc[1:].copy()
        reset_row = (deltas < 0).any(axis=1)
        deltas = deltas.mask(deltas < 0, curr_after)
        ts_end = group_with_start["ts"].iloc[1:]
        bucket_start = (ts_end - pd.Timedelta("1ns")).dt.floor(interval)
        mask = (bucket_start >= start_ts) & (bucket_start < end_ts)
        if not mask.any():
            continue

        deltas = deltas[mask]
        reset_row = reset_row[mask]
        bucket_start = bucket_start[mask]
        grouped = deltas.groupby(bucket_start).sum()
        reset_grouped = reset_row.groupby(bucket_start).any()

        for bstart, row in grouped.iterrows():
            out.append(
                {
                    "db_name": db,
                    "usage_start_time": bstart.to_pydatetime(),
                    "usage_end_time": (bstart + bucket_td).to_pydatetime(),
                    "total_exec_ms_delta": float(row["total_exec_ms"]),
                    "total_calls_delta": int(row["total_calls"]),
                    "total_rows_delta": int(row["total_rows"]),
                    "counter_reset": bool(reset_grouped.loc[bstart]),
                }
            )

    return pd.DataFrame(out)


def get_database_total_size_gib(
    connection_uri: str,
    database_name: Optional[str] = None,
) -> pd.DataFrame:
    parsed = urlparse(connection_uri)
    if not parsed.scheme:
        raise ValueError("Invalid connection_uri (missing scheme)")

    if database_name:
        query = """
            SELECT
                %s::text AS db_name,
                pg_database_size(%s)::bigint AS database_size_bytes;
        """
        params = [database_name, database_name]
    else:
        query = """
            SELECT
                datname AS db_name,
                pg_database_size(datname)::bigint AS database_size_bytes
            FROM pg_database
            WHERE datallowconn
            ORDER BY datname;
        """
        params = []

    conn = None
    try:
        conn = psycopg2.connect(connection_uri)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
    finally:
        if conn is not None:
            conn.close()

    df = (
        pd.DataFrame(rows)
        if rows
        else pd.DataFrame(columns=["db_name", "database_size_bytes"])
    )
    if not df.empty:
        df["database_size_gib"] = df["database_size_bytes"].astype(float) / (
            1024.0 ** 3
        )
    else:
        df["database_size_gib"] = []
    return df


def _normalize_database_status_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime.timedelta):
        return str(value)
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, pd.Timedelta):
        return str(value)
    return value


def get_postgresql_database_status(
    connection_uri: str,
    *,
    database_name: Optional[str] = None,
    schema_name: Optional[str] = None,
    connect_fn=None,
) -> dict[str, Any]:
    parsed = urlparse(connection_uri)
    if not parsed.scheme:
        raise ValueError("Invalid connection_uri (missing scheme)")

    resolved_database_name = database_name or parsed.path.lstrip("/")
    if not resolved_database_name:
        raise ValueError("No database name found in connection_uri")

    schema_name = _default_postgresql_schema(schema_name)
    connect_fn = connect_fn or psycopg2.connect
    with closing(connect_fn(connection_uri)) as conn, conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = %s
                  AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """,
                [schema_name],
            )
            table_rows = cur.fetchall() or []
            all_table_names = [
                row["table_name"] for row in table_rows if row.get("table_name")
            ]

            cur.execute(
                """
                SELECT
                    %s::text AS db_name,
                    pg_database_size(%s)::bigint AS database_size_bytes
                """,
                [resolved_database_name, resolved_database_name],
            )
            size_row = cur.fetchone() or {}

    database_size_bytes = int(size_row.get("database_size_bytes", 0) or 0)
    database_size_gib = database_size_bytes / float(1024.0 ** 3)

    return {
        "database_name": resolved_database_name,
        "all_table_names": all_table_names,
        "table_count": len(all_table_names),
        "storage": {
            "database_size_bytes": database_size_bytes,
            "database_size_gib": database_size_gib,
        },
    }


def ensure_database_usage_snapshot_table(
    connection_uri: str,
    snapshot_table: str = DB_USAGE_SNAPSHOT_TABLE,
) -> None:
    parsed = urlparse(connection_uri)
    db_name = parsed.path.lstrip("/")
    if not db_name:
        raise ValueError("No database name found in connection_uri")

    conn = None
    try:
        conn = psycopg2.connect(connection_uri)
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements;")
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {snapshot_table} (
                    ts            timestamptz      NOT NULL DEFAULT now(),
                    db_name       text             NOT NULL,
                    total_exec_ms double precision NOT NULL,
                    total_calls   bigint           NOT NULL,
                    total_rows    bigint           NOT NULL,
                    PRIMARY KEY (db_name, ts)
                );
                """
            )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def insert_database_usage_snapshot(
    connection_uri: str,
    snapshot_table: str = DB_USAGE_SNAPSHOT_TABLE,
) -> None:
    conn = None
    try:
        conn = psycopg2.connect(connection_uri)
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {snapshot_table} (
                    ts,
                    db_name,
                    total_exec_ms,
                    total_calls,
                    total_rows
                )
                SELECT
                    now() AS ts,
                    d.datname AS db_name,
                    COALESCE(SUM(s.total_exec_time), 0) AS total_exec_ms,
                    COALESCE(SUM(s.calls), 0)           AS total_calls,
                    COALESCE(SUM(s.rows), 0)            AS total_rows
                FROM pg_database d
                LEFT JOIN pg_stat_statements s
                    ON s.dbid = d.oid
                WHERE d.datistemplate = FALSE
                  AND d.datallowconn = TRUE
                GROUP BY d.datname;
                """
            )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def snapshot_postgresql_database_usage(
    connection_uri: str,
    snapshot_table: str = DB_USAGE_SNAPSHOT_TABLE,
) -> None:
    ensure_database_usage_snapshot_table(
        connection_uri=connection_uri,
        snapshot_table=snapshot_table,
    )
    insert_database_usage_snapshot(
        connection_uri=connection_uri,
        snapshot_table=snapshot_table,
    )


class PostgreSQLOperations:
    @staticmethod
    def _serialize_index_stat_datetime(
        value: Optional[datetime.datetime],
    ) -> Optional[str]:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return value.isoformat()

    @staticmethod
    def _build_multi_index_stats_payload(
        rows: Sequence[Mapping[str, Any]],
        *,
        index_dimension_names: Sequence[str],
        global_max_index_value: Optional[datetime.datetime],
        global_min_index_value: Optional[datetime.datetime],
    ) -> dict[str, Any]:
        index_progress: dict[str, Any] = {}
        index_min: dict[str, Any] = {}

        def set_nested_value(tree: dict[str, Any], path: Sequence[Any], value):
            current = tree
            for dimension_value in path[:-1]:
                current = current.setdefault(statistics_key(dimension_value), {})
            if path:
                current[statistics_key(path[-1])] = value

        for row in rows:
            max_time_index = row["max_time_index"]
            min_time_index = row["min_time_index"]
            if max_time_index is None:
                continue
            coordinate_path = [
                row[index_dimension_name]
                for index_dimension_name in index_dimension_names
            ]
            set_nested_value(
                index_progress,
                coordinate_path,
                PostgreSQLOperations._serialize_index_stat_datetime(max_time_index),
            )
            set_nested_value(
                index_min,
                coordinate_path,
                PostgreSQLOperations._serialize_index_stat_datetime(min_time_index),
            )

        return {
            "_GLOBAL_": {
                "max": PostgreSQLOperations._serialize_index_stat_datetime(
                    global_max_index_value
                ),
                "min": PostgreSQLOperations._serialize_index_stat_datetime(
                    global_min_index_value
                ),
            },
            "index_progress": index_progress,
            "index_min": index_min,
        }

    def _get_status_connection_uri(self) -> str:
        connection_uri = self.connection_uri
        get_observability_connection_uri = getattr(
            self,
            "get_observability_connection_uri",
            None,
        )
        if callable(get_observability_connection_uri):
            resolved_connection_uri = get_observability_connection_uri()
            if resolved_connection_uri:
                connection_uri = resolved_connection_uri

        return connection_uri

    def get_database_status(self, *, database_name: Optional[str] = None) -> dict[str, Any]:
        return get_postgresql_database_status(
            self._get_status_connection_uri(),
            database_name=database_name,
            schema_name=getattr(self, "default_schema", None),
        )

    def get_last_observation_by_index_dimensions(
        self,
        table_name,
        is_multi_index: bool,
        index_dimension_names: Sequence[str],
        dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
        index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
        dimension_range_map: Optional[Sequence[Mapping[str, Any]]] = None,
        time_index_name: str = "time_index",
    ):
        if is_multi_index is False:
            if not dimension_range_map:
                return get_last_row_type1(
                    table_name=table_name,
                    connection_uri=self.connection_uri,
                    time_index_name=time_index_name,
                )
            rows = get_last_rows_by_index_dimensions(
                table_name=table_name,
                connection_uri=self.connection_uri,
                time_index_name=time_index_name,
                index_dimension_names=index_dimension_names,
                dimension_filters=dimension_filters or {},
                index_coordinates=index_coordinates,
                dimension_range_map=dimension_range_map,
            )
            return rows
        if not index_dimension_names:
            raise ValueError("index_dimension_names is required for multi-index lookups.")
        return get_last_rows_by_index_dimensions(
            table_name=table_name,
            connection_uri=self.connection_uri,
            time_index_name=time_index_name,
            index_dimension_names=index_dimension_names,
            dimension_filters=dimension_filters or {},
            index_coordinates=index_coordinates,
            dimension_range_map=dimension_range_map,
        )

    def execute_query(self, query):
        try:
            with self.get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    if cursor.description:
                        rows = cursor.fetchall()
                    else:
                        rows = None
                    conn.commit()
            return rows
        except Exception as exc:
            logger.error("database_operation_failed", error_type=type(exc).__name__, exc_info=exc)
            raise

    def get_all_table_names(self, *, schema_name: Optional[str] = None):
        schema_name = _default_postgresql_schema(
            schema_name or getattr(self, "default_schema", None)
        )
        query = """
           SELECT table_name
           FROM information_schema.tables
           WHERE table_schema = %s
           """
        with self.get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(query, [schema_name])
                table_names = cursor.fetchall()
        return [table[0] for table in table_names]

    def delete_table(
        self,
        table_name: str,
        *,
        schema_name: Optional[str] = None,
        cascade: bool = True,
    ):
        schema_name = _default_postgresql_schema(
            schema_name or getattr(self, "default_schema", None)
        )
        logger.info(f"delete table {schema_name}.{table_name}")
        cascade_clause = sql.SQL(" CASCADE") if cascade else sql.SQL("")
        with self.get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP TABLE IF EXISTS {}{}").format(
                    sql.Identifier(*([schema_name] if schema_name else []), table_name),
                    cascade_clause,
                )
            )
            logger.info(f"Table {schema_name}.{table_name} dropped (if it existed).")

    def truncate_tables_data(
        self,
        *,
        table_names: Sequence[str],
        schema_name: str = "",
        restart_identity: bool = True,
    ) -> dict[str, Any]:
        normalized_table_names = [
            str(table_name or "").strip()
            for table_name in table_names
            if str(table_name or "").strip()
        ]
        if not normalized_table_names:
            raise ValueError("At least one table name is required.")

        def _with_schema(table_name: str) -> str:
            if "." in table_name or not schema_name:
                return table_name
            return f"{schema_name}.{table_name}"

        table_identifiers = [
            _qualified_identifier(_with_schema(table_name))
            for table_name in normalized_table_names
        ]
        restart_identity_clause = (
            sql.SQL(" RESTART IDENTITY") if restart_identity else sql.SQL("")
        )
        with self.get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("TRUNCATE TABLE {}{}").format(
                    sql.SQL(", ").join(table_identifiers),
                    restart_identity_clause,
                )
            )

        return {
            "truncated": True,
            "table_count": len(normalized_table_names),
            "table_names": normalized_table_names,
            "restart_identity": bool(restart_identity),
        }

    @staticmethod
    def _normalize_db_identifier(name: str, *, max_length: int = 63) -> str:
        identifier = str(name or "").strip()
        if len(identifier) <= max_length:
            return identifier
        digest = sha1(identifier.encode("utf-8")).hexdigest()[:8]
        return f"{identifier[: max_length - 9]}_{digest}"

    @staticmethod
    def _map_on_delete_action(action: str) -> str:
        normalized = str(action or "restrict").strip().lower().replace(" ", "_")
        mapping = {
            "cascade": "CASCADE",
            "restrict": "RESTRICT",
            "no_action": "NO ACTION",
            "set_null": "SET NULL",
            "set_default": "SET DEFAULT",
        }
        return mapping.get(normalized, "RESTRICT")

    @staticmethod
    def _quote_identifier(name: str) -> str:
        return f'"{str(name).replace(chr(34), chr(34) + chr(34))}"'

    @staticmethod
    def _projection_value(projection, key: str, default=None):
        if isinstance(projection, Mapping):
            return projection.get(key, default)
        return getattr(projection, key, default)

    @classmethod
    def _get_dynamic_table_foreign_key_projections(cls, metadata):
        projections_manager = getattr(metadata, "foreign_keys", None)
        if projections_manager is None:
            return []
        if hasattr(projections_manager, "select_related"):
            return projections_manager.select_related("target_table")
        if hasattr(projections_manager, "all"):
            return projections_manager.all()
        return list(projections_manager or [])

    def _render_dynamic_table_foreign_key_constraints(
        self,
        *,
        metadata,
        all_tables: Sequence[str],
    ) -> list[str]:
        projections = self._get_dynamic_table_foreign_key_projections(metadata)
        all_table_names = set(all_tables)
        constraints = []
        validation_errors: dict[str, list[str]] = {}
        for projection in projections:
            target_meta_table = self._projection_value(projection, "target_table")
            if isinstance(target_meta_table, str):
                target_table_name = target_meta_table
            else:
                target_table_name = (
                    getattr(target_meta_table, "table_name", None)
                    or getattr(target_meta_table, "physical_table_name", None)
                    or getattr(target_meta_table, "storage_hash", None)
                )

            projection_name = self._projection_value(projection, "name")
            if target_table_name not in all_table_names:
                validation_errors.setdefault("foreign_keys", []).append(
                    (
                        f"Foreign key '{projection_name}' target physical table "
                        f"'{target_table_name}' does not exist."
                    )
                )
                continue

            source_columns = [
                self._quote_identifier(column)
                for column in self._projection_value(projection, "source_columns", [])
            ]
            target_columns = [
                self._quote_identifier(column)
                for column in self._projection_value(projection, "target_columns", [])
            ]
            constraints.append(
                "CONSTRAINT {name} FOREIGN KEY ({source_columns}) "
                "REFERENCES {target_table} ({target_columns}) ON DELETE {on_delete}".format(
                    name=self._quote_identifier(projection_name),
                    source_columns=", ".join(source_columns),
                    target_table=self._quote_identifier(target_table_name),
                    target_columns=", ".join(target_columns),
                    on_delete=self._map_on_delete_action(
                        self._projection_value(projection, "on_delete")
                    ),
                )
            )

        if validation_errors:
            raise ValidationError(validation_errors)
        return constraints

    def _render_time_indexed_foreign_key_constraints(
        self,
        *,
        metadata,
        all_tables: Sequence[str],
    ) -> list[str]:
        return self._render_dynamic_table_foreign_key_constraints(
            metadata=metadata,
            all_tables=all_tables,
        )

    def _create_multi_index_base_table(self, metadata):
        schema_name = _default_postgresql_schema(
            getattr(metadata, "schema_name", None)
            or getattr(metadata, "physical_schema", None)
            or getattr(self, "default_schema", None)
        )
        all_tables = self.get_all_table_names(schema_name=schema_name)
        table_name = metadata.table_name
        if table_name in all_tables:
            raise ValidationError({"physical_table_name": ["Physical table already exists."]})

        definitions = []
        column_types_by_name = metadata.get_time_indexed_column_types_by_name()
        index_names = set(metadata.get_time_indexed_index_names())
        for column_name, column_type in column_types_by_name.items():
            postgres_type = DTYPES_MAP_TO_POSTGRES.get(str(column_type).lower())
            if postgres_type is None:
                raise UnsupportedColumnTypeError(column_name=column_name, column_type=column_type)
            not_null = " NOT NULL" if column_name in index_names else ""
            definitions.append(f"{_quote_pg_identifier(column_name)} {postgres_type}{not_null}")
        definitions.extend(self._render_dynamic_table_foreign_key_constraints(
            metadata=metadata, all_tables=all_tables,
        ))
        query = (
            f"CREATE TABLE {_quote_pg_identifier(schema_name)}.{_quote_pg_identifier(table_name)} "
            f"({', '.join(definitions)})"
        )
        self.execute_query(query)


    def _create_multi_index_extra_indices(self, metadata):
        for index_query in self.get_index_queries(metadata):
            self.execute_query(index_query)

    def create_multi_index_table_for_metadata(
        self,
        metadata,
        add_partitions: Optional[bool] = None,
    ):
        self._create_multi_index_base_table(metadata)
        self._create_multi_index_extra_indices(metadata)

    def get_index_queries(self, metadata):
        table_name = metadata.table_name
        schema_name = _default_postgresql_schema(
            getattr(metadata, "schema_name", None)
            or getattr(metadata, "physical_schema", None)
            or getattr(self, "default_schema", None)
        )
        index_queries = []
        for index in metadata.get_time_indexed_indexes():
            index_name = self._projection_value(index, "name")
            if not index_name:
                continue
            unique = bool(self._projection_value(index, "unique", False))
            index_type = "UNIQUE INDEX" if unique else "INDEX"
            expression = self._projection_value(index, "expression")
            if expression:
                index_q = expression
            else:
                columns = [
                    self._quote_identifier(column)
                    for column in self._projection_value(index, "columns", [])
                ]
                if unique:
                    index_q = f"({', '.join(columns)})"
                else:
                    method = str(
                        self._projection_value(index, "method", "btree") or "btree"
                    ).upper()
                    index_q = f"USING {method} ({', '.join(columns)})"

            index_queries.append(
                f"CREATE {index_type} IF NOT EXISTS {_quote_pg_identifier(index_name)} "
                f"ON {_quote_pg_identifier(schema_name)}.{_quote_pg_identifier(table_name)} {index_q};"
            )
        return index_queries

    def insert_into_multi_index_table(
        self,
        time_indexed_profile,
        chunk_stats: dict,
        records: list,
        overwrite: bool,
    ):
        time_index_name = time_indexed_profile.time_index_name
        index_names = time_indexed_profile.index_names

        serialized_data_frame = pd.DataFrame(records)
        serialized_data_frame = normalize_temporal_dataframe_columns(
            serialized_data_frame,
            time_indexed_profile.get_time_indexed_column_types_by_name(),
        )
        grouped_dates = None
        if len(index_names) > 1:
            grouped_dates = serialized_data_frame.groupby(index_names[1:])[
                time_index_name
            ].agg(["min", "max"])

        direct_table_update(
            table_name=time_indexed_profile.table_name,
            schema_name=(
                getattr(time_indexed_profile, "schema_name", None)
                or getattr(time_indexed_profile, "physical_schema", None)
                or getattr(
                    time_indexed_profile.data_source.get_concrete_instance(),
                    "default_schema",
                    None,
                )
            ),
            table_is_empty=time_indexed_profile._multi_index_stats_file is None,
            index_names=index_names,
            grouped_dates=grouped_dates,
            column_types_by_name=time_indexed_profile.get_time_indexed_column_types_by_name(),
            time_series_orm_db_connection=(
                time_indexed_profile.data_source.get_concrete_instance().connection_uri
            ),
            use_chunks=False,
            overwrite=overwrite,
            time_index_name=time_index_name,
            serialized_data_frame=serialized_data_frame,
        )

    def get_metadata_table_latest_value(self, metadata):
        query = f"""SELECT {metadata.time_index_name}
                    FROM {metadata.table_name}
                    ORDER BY {metadata.time_index_name} DESC
                    LIMIT 1;"""
        all_rows = self.execute_query(query)
        return all_rows[0]

    def delete_after_date(
        self,
        metadata,
        start_date: Optional[datetime.datetime],
        index_dimension_names: Optional[Sequence[str]] = None,
        dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
        index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
    ):
        time_indexed_profile = metadata
        table_identifier = _qualified_identifier(metadata.table_name)
        time_index_identifier = sql.Identifier(
            time_indexed_profile.time_index_name
        )
        index_dimension_names = list(index_dimension_names or [])
        dimension_filters = {
            dimension_name: list(values or [])
            for dimension_name, values in (dimension_filters or {}).items()
            if values
        }
        index_coordinates = list(index_coordinates or [])
        scoped_delete = bool(dimension_filters or index_coordinates)

        if scoped_delete and not time_indexed_profile.is_multi_index:
            raise ValueError(
                "Dimension filters are only supported for multi-index tables."
            )
        if scoped_delete and not index_dimension_names:
            raise ValueError("index_dimension_names is required for scoped tail deletes.")
        if start_date is None and not scoped_delete:
            raise ValueError(
                "start_date is required unless dimension_filters or "
                "index_coordinates are supplied."
            )

        with self.get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(
                        table_identifier
                    )
                )
                delete_filters = []
                delete_params: List[Any] = []
                if start_date is not None:
                    delete_filters.append(
                        sql.SQL("{} >= %s").format(time_index_identifier)
                    )
                    delete_params.append(start_date)

                for dimension_name, dimension_values in dimension_filters.items():
                    delete_filters.append(
                        sql.SQL("{} = ANY(%s)").format(sql.Identifier(dimension_name))
                    )
                    delete_params.append(dimension_values)

                if index_coordinates:
                    coordinate_clauses = []
                    for coordinate in index_coordinates:
                        coordinate_clauses.append(
                            sql.SQL("(")
                            + sql.SQL(" AND ").join(
                                sql.SQL("{} = %s").format(sql.Identifier(dimension_name))
                                for dimension_name in index_dimension_names
                            )
                            + sql.SQL(")")
                        )
                        delete_params.extend(
                            coordinate.get(dimension_name)
                            for dimension_name in index_dimension_names
                        )
                    delete_filters.append(
                        sql.SQL("(")
                        + sql.SQL(" OR ").join(coordinate_clauses)
                        + sql.SQL(")")
                    )

                cursor.execute(
                    sql.SQL("DELETE FROM {} WHERE {}").format(
                        table_identifier,
                        sql.SQL(" AND ").join(delete_filters),
                    ),
                    delete_params,
                )
                deleted_count = cursor.rowcount or 0

                cursor.execute(
                    sql.SQL(
                        """
                        SELECT
                            MAX({time_index}) AS global_max_index_value,
                            MIN({time_index}) AS global_min_index_value
                        FROM {table_name}
                        """
                    ).format(
                        time_index=time_index_identifier,
                        table_name=table_identifier,
                    )
                )
                stats_row = cursor.fetchone() or {}

                multi_index_stats = None
                if time_indexed_profile.is_multi_index:
                    if not index_dimension_names:
                        index_dimension_names = [
                            index_name
                            for index_name in time_indexed_profile.index_names
                            if index_name != time_indexed_profile.time_index_name
                        ]
                    if not index_dimension_names:
                        raise ValueError(
                            "index_dimension_names is required to rebuild multi-index stats."
                        )
                    selected_dimensions = sql.SQL(", ").join(
                        sql.Identifier(index_dimension_name)
                        for index_dimension_name in index_dimension_names
                    )
                    cursor.execute(
                        sql.SQL(
                            """
                            SELECT
                                {selected_dimensions},
                                MAX({time_index}) AS max_time_index,
                                MIN({time_index}) AS min_time_index
                            FROM {table_name}
                            GROUP BY {selected_dimensions}
                            """
                        ).format(
                            selected_dimensions=selected_dimensions,
                            time_index=time_index_identifier,
                            table_name=table_identifier,
                        )
                    )
                    multi_index_stats = self._build_multi_index_stats_payload(
                        cursor.fetchall() or [],
                        index_dimension_names=index_dimension_names,
                        global_max_index_value=stats_row.get("global_max_index_value"),
                        global_min_index_value=stats_row.get("global_min_index_value"),
                    )
                conn.commit()

        global_max_index_value = stats_row.get("global_max_index_value")
        table_empty = global_max_index_value is None

        if table_empty:
            multi_index_stats = None
        elif time_indexed_profile.is_multi_index and multi_index_stats is None:
            multi_index_stats = None

        return {
            "deleted_count": deleted_count,
            "global_max_index_value": global_max_index_value,
            "multi_index_stats": multi_index_stats,
            "multi_index_column_stats": None,
            "table_empty": table_empty,
            "unique_identifier_list": [],
            "dimension_filters": dimension_filters,
            "index_coordinates": index_coordinates,
        }

    def get_and_set_table_latest_value_by_indices(
        self,
        time_indexed_profile,
        use_min_max_for_multi_index=True,
    ):
        use_min_max_for_multi_index = (
            False
            if time_indexed_profile.multi_index_stats is None
            else use_min_max_for_multi_index
        )

        if time_indexed_profile.is_multi_index:
            index_dimension_names = list(
                time_indexed_profile.get_index_dimension_names()
            )
            if not index_dimension_names:
                raise ValueError(
                    "Multi-index latest-value rebuild requires index dimensions."
                )
            table_identifier = _qualified_identifier(
                time_indexed_profile.table_name
            )
            time_index_identifier = sql.Identifier(
                "t", time_indexed_profile.time_index_name
            )
            selected_dimensions = sql.SQL(", ").join(
                sql.Identifier("t", dimension_name)
                for dimension_name in index_dimension_names
            )
            query_full = sql.SQL(
                """
                SELECT
                    {selected_dimensions},
                    MAX({time_index}) AS "time_index"
                FROM {table_name} t
                GROUP BY {selected_dimensions}
                """
            ).format(
                selected_dimensions=selected_dimensions,
                time_index=time_index_identifier,
                table_name=table_identifier,
            )

            query = query_full
            query_params: List[Any] = []
            used_partial_query = False

            if use_min_max_for_multi_index:
                progress_coordinates = [
                    (coordinate, str_to_datetime(progress_value))
                    for coordinate, progress_value in (
                        time_indexed_profile.iter_index_progress_coordinates()
                    )
                    if progress_value is not None
                ]
                if progress_coordinates:
                    min_progress = min(
                        progress_value
                        for _, progress_value in progress_coordinates
                    )
                    coordinate_placeholders = sql.SQL(", ").join(
                        sql.SQL("(")
                        + sql.SQL(", ").join(
                            sql.Placeholder() for _ in index_dimension_names
                        )
                        + sql.SQL(")")
                        for _ in progress_coordinates
                    )
                    tracked_columns = sql.SQL(", ").join(
                        sql.Identifier(dimension_name)
                        for dimension_name in index_dimension_names
                    )
                    tracked_match = sql.SQL(" AND ").join(
                        sql.SQL("{} = {}").format(
                            sql.Identifier("tracked", dimension_name),
                            sql.Identifier("t", dimension_name),
                        )
                        for dimension_name in index_dimension_names
                    )
                    query = sql.SQL(
                        """
                        WITH tracked({tracked_columns}) AS (VALUES {coordinate_values})
                        SELECT
                            {selected_dimensions},
                            MAX({time_index}) AS "time_index"
                        FROM {table_name} t
                        WHERE {time_index} >= %s
                           OR NOT EXISTS (
                               SELECT 1
                               FROM tracked
                               WHERE {tracked_match}
                           )
                        GROUP BY {selected_dimensions}
                        """
                    ).format(
                        tracked_columns=tracked_columns,
                        coordinate_values=coordinate_placeholders,
                        selected_dimensions=selected_dimensions,
                        time_index=time_index_identifier,
                        table_name=table_identifier,
                        tracked_match=tracked_match,
                    )
                    query_params = [
                        coordinate[dimension_name]
                        for coordinate, _ in progress_coordinates
                        for dimension_name in index_dimension_names
                    ]
                    query_params.append(min_progress)
                    used_partial_query = True
        else:
            index_dimension_names = []
            used_partial_query = False
            query_params = []
            query = sql.SQL(
                """
                SELECT {time_index} AS "time_index"
                FROM {table_name}
                ORDER BY {time_index} DESC
                LIMIT 1
                """
            ).format(
                time_index=sql.Identifier(
                    time_indexed_profile.time_index_name
                ),
                table_name=_qualified_identifier(
                    time_indexed_profile.table_name
                ),
            )

        df = execute_query_as_df(self.connection_uri, query, params=query_params)
        logger.info(
            f"Queried latest values in table {time_indexed_profile.table_name} "
        )

        if (
            df.shape[0] == 0
            and time_indexed_profile.is_multi_index
            and used_partial_query
        ):
            df = execute_query_as_df(self.connection_uri, query_full, params=[])

        multi_index_latest_value = None
        if df.shape[0] == 0:
            return None, None

        latest_value = df["time_index"].max()

        if time_indexed_profile.is_multi_index:
            multi_index_latest_value = {}
            for row in df.to_dict(orient="records"):
                current_node = multi_index_latest_value
                for dimension_name in index_dimension_names[:-1]:
                    current_node = current_node.setdefault(
                        str(row[dimension_name]),
                        {},
                    )
                current_node[str(row[index_dimension_names[-1]])] = row["time_index"]

        return latest_value, multi_index_latest_value


def fetch_time_scale_data(
    legacy_range_map,
    table_name: str,
    start_date: Optional[Union[datetime.datetime, int, float]],
    end_date: Optional[Union[datetime.datetime, int, float]],
    time_index_name: str,
    limit: int,
    offset: int,
    great_or_equal: bool,
    filter_by_dimensions: bool,
    connection_uri: str,
    less_or_equal: bool,
    legacy_identifier_list,
    columns: List[str],
    index_dimension_names: Optional[Sequence[str]] = None,
    dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
    index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
    dimension_range_map: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict:
    # Positional placeholders remain for older internal call sites. Backend
    # storage code receives normalized dimension filters, coordinates, and
    # ranges.
    index_dimension_names = list(index_dimension_names or [])

    dimension_filters = {
        dimension_name: list(values or [])
        for dimension_name, values in (dimension_filters or {}).items()
        if values
    }

    dimension_range_map = list(dimension_range_map or [])

    table_identifier = _qualified_identifier(table_name)
    time_identifier = sql.Identifier(time_index_name)
    if columns is not None:
        selected_columns = _dedup_keep_order(
            [time_index_name, *index_dimension_names, *columns]
        )
        select_list = sql.SQL(", ").join(
            sql.SQL("r.") + sql.Identifier(column_name)
            for column_name in selected_columns
        )
    else:
        select_list = sql.SQL("r.*")

    filters, params = _build_dimension_query_predicates(
        table_alias="r",
        time_index_name=time_index_name,
        index_dimension_names=index_dimension_names,
        start_date=start_date,
        end_date=end_date,
        great_or_equal=great_or_equal,
        less_or_equal=less_or_equal,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
    )
    order_columns = [sql.SQL("r.") + time_identifier]
    if index_dimension_names:
        order_columns.extend(
            sql.SQL("r.") + sql.Identifier(dimension_name)
            for dimension_name in index_dimension_names
        )
    query = sql.SQL(
        "SELECT {select_list} FROM {table} AS r "
        "{where_clause} "
        "ORDER BY {order_columns} "
        "LIMIT %s OFFSET %s"
    ).format(
        select_list=select_list,
        table=table_identifier,
        where_clause=(
            sql.SQL("WHERE ") + sql.SQL(" AND ").join(filters)
            if filters
            else sql.SQL("")
        ),
        order_columns=sql.SQL(", ").join(order_columns),
    )
    params.extend([limit, offset])

    results = []
    try:
        conn = psycopg2.connect(connection_uri)
        cursor = conn.cursor()
        cursor.execute(query, params)
        rows = cursor.fetchall()
        colnames = [desc[0] for desc in cursor.description]
        results = [dict(zip(colnames, row)) for row in rows]

        if results:
            df = pd.DataFrame(results)
            df_cleaned = df.replace({np.nan: None})
            results = df_cleaned.to_dict(orient="records")
    except Exception as exc:
        logger.error("Failed to connect to database.", exc_info=True)
        return {"error": f"Error retrieving data: {str(exc)}"}
    finally:
        if "cursor" in locals():
            cursor.close()
        if "conn" in locals():
            conn.close()

    returned_count = len(results)
    next_offset = offset + limit if returned_count == limit else None

    return {
        "results": results,
        "limit": limit,
        "offset": offset,
        "returned_count": returned_count,
        "next_offset": next_offset,
    }


def _typed_placeholder(
    *,
    column_types_by_name: Optional[Mapping[str, Any]],
    column_name: str,
) -> sql.Composable:
    postgres_type = _postgres_type_for_column(column_types_by_name, column_name)
    if postgres_type is None:
        return sql.Placeholder()
    return sql.SQL("CAST(%s AS {})").format(sql.SQL(postgres_type))


def _typed_array_placeholder(
    *,
    column_types_by_name: Optional[Mapping[str, Any]],
    column_name: str,
) -> sql.Composable:
    postgres_type = _postgres_type_for_column(column_types_by_name, column_name)
    if postgres_type is None:
        return sql.Placeholder()
    return sql.SQL("CAST(%s AS {}[])").format(sql.SQL(postgres_type))


def fetch_time_scale_tail_data(
    *,
    table_name: str,
    time_index_name: str,
    limit: int,
    offset: int,
    connection_uri: str,
    ascending: bool = False,
    columns: Optional[List[str]] = None,
    index_dimension_names: Optional[Sequence[str]] = None,
    dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
    index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
    column_types_by_name: Optional[Mapping[str, Any]] = None,
) -> Dict:
    """Fetch head/tail rows from a timestamped dynamic table without dates."""

    index_dimension_names = list(index_dimension_names or [])
    dimension_filters = {
        dimension_name: list(values or [])
        for dimension_name, values in (dimension_filters or {}).items()
        if values
    }
    index_coordinates = list(index_coordinates or [])

    table_identifier = _qualified_identifier(table_name)
    time_identifier = sql.Identifier(time_index_name)
    if columns is not None:
        selected_columns = _dedup_keep_order(
            [time_index_name, *index_dimension_names, *columns]
        )
        select_list = sql.SQL(", ").join(
            sql.SQL("r.") + sql.Identifier(column_name)
            for column_name in selected_columns
        )
    else:
        select_list = sql.SQL("r.*")

    filters = []
    params: List[Any] = []
    for dimension_name, values in dimension_filters.items():
        if not values:
            continue
        filters.append(
            sql.SQL("r.{dimension_name} = ANY({values})").format(
                dimension_name=sql.Identifier(dimension_name),
                values=_typed_array_placeholder(
                    column_types_by_name=column_types_by_name,
                    column_name=dimension_name,
                ),
            )
        )
        params.append(list(values))

    if index_coordinates:
        coordinate_clauses = []
        for coordinate in index_coordinates:
            coordinate_clauses.append(
                sql.SQL("(")
                + sql.SQL(" AND ").join(
                    sql.SQL("r.{dimension_name} = {value}").format(
                        dimension_name=sql.Identifier(dimension_name),
                        value=_typed_placeholder(
                            column_types_by_name=column_types_by_name,
                            column_name=dimension_name,
                        ),
                    )
                    for dimension_name in index_dimension_names
                )
                + sql.SQL(")")
            )
            params.extend(
                coordinate.get(dimension_name)
                for dimension_name in index_dimension_names
            )
        filters.append(
            sql.SQL("(") + sql.SQL(" OR ").join(coordinate_clauses) + sql.SQL(")")
        )

    time_order = sql.SQL("ASC") if ascending else sql.SQL("DESC")
    order_columns = [sql.SQL("r.") + time_identifier + sql.SQL(" ") + time_order]
    if index_dimension_names:
        order_columns.extend(
            sql.SQL("r.") + sql.Identifier(dimension_name) + sql.SQL(" ASC")
            for dimension_name in index_dimension_names
        )

    query = sql.SQL(
        "SELECT {select_list} FROM {table} AS r "
        "{where_clause} "
        "ORDER BY {order_columns} "
        "LIMIT %s OFFSET %s"
    ).format(
        select_list=select_list,
        table=table_identifier,
        where_clause=(
            sql.SQL("WHERE ") + sql.SQL(" AND ").join(filters)
            if filters
            else sql.SQL("")
        ),
        order_columns=sql.SQL(", ").join(order_columns),
    )
    params.extend([limit, offset])

    results = []
    try:
        conn = psycopg2.connect(connection_uri)
        cursor = conn.cursor()
        cursor.execute(query, params)
        rows = cursor.fetchall()
        colnames = [desc[0] for desc in cursor.description]
        results = [dict(zip(colnames, row)) for row in rows]

        if results:
            df = pd.DataFrame(results)
            df_cleaned = df.replace({np.nan: None})
            results = df_cleaned.to_dict(orient="records")
    except Exception as exc:
        logger.error("Failed to connect to database.", exc_info=True)
        return {"error": f"Error retrieving data: {str(exc)}"}
    finally:
        if "cursor" in locals():
            cursor.close()
        if "conn" in locals():
            conn.close()

    returned_count = len(results)
    next_offset = offset + limit if returned_count == limit else None

    return {
        "results": results,
        "limit": limit,
        "offset": offset,
        "returned_count": returned_count,
        "next_offset": next_offset,
        "order": "asc" if ascending else "desc",
    }


_ALLOWED_START = re.compile(r"^(select|with|explain)\b", re.IGNORECASE)
_FORBIDDEN_READ_ONLY_PATTERNS = [
    (
        re.compile(r"\bexplain\s+analyze\b", re.IGNORECASE),
        "EXPLAIN ANALYZE is not allowed.",
    ),
    (
        re.compile(r"\bpg_sleep\s*\(", re.IGNORECASE),
        "pg_sleep is not allowed.",
    ),
]
_RETRYABLE_SQLSTATES = {"40001", "40P01"}


def fetch_time_scale_raw_query(
    raw_query: str,
    connection_uri: str,
    max_rows: int = 14000,
    statement_timeout_ms: int = 15000,
) -> Dict[str, Any]:
    """Execute a single read-only SQL statement with bounded server-side guards."""

    query = (raw_query or "").strip()
    if not query:
        return {
            "ok": False,
            "results": [],
            "truncated": False,
            "max_rows": int(max_rows),
            "row_count": 0,
            "error": {
                "kind": "validation_error",
                "message": "Provide raw_query",
                "retryable": False,
                "sqlstate": None,
            },
        }

    if query.endswith(";"):
        query = query[:-1].strip()
    if ";" in query:
        return {
            "ok": False,
            "results": [],
            "truncated": False,
            "max_rows": int(max_rows),
            "row_count": 0,
            "error": {
                "kind": "validation_error",
                "message": "Only a single SQL statement is allowed (no ';' in the middle).",
                "retryable": False,
                "sqlstate": None,
            },
        }

    if not _ALLOWED_START.match(query):
        return {
            "ok": False,
            "results": [],
            "truncated": False,
            "max_rows": int(max_rows),
            "row_count": 0,
            "error": {
                "kind": "validation_error",
                "message": "Only SELECT/WITH/EXPLAIN queries are allowed.",
                "retryable": False,
                "sqlstate": None,
            },
        }

    for pattern, message in _FORBIDDEN_READ_ONLY_PATTERNS:
        if pattern.search(query):
            return {
                "ok": False,
                "results": [],
                "truncated": False,
                "max_rows": int(max_rows),
                "row_count": 0,
                "error": {
                    "kind": "validation_error",
                    "message": message,
                    "retryable": False,
                    "sqlstate": None,
                },
            }

    conn = None
    try:
        options = (
            f"-c statement_timeout={int(statement_timeout_ms)} "
            f"-c default_transaction_read_only=on "
            f"-c lock_timeout=5000"
        )
        conn = psycopg2.connect(connection_uri, options=options)
        conn.set_session(readonly=True, autocommit=True)

        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(query)
            rows = cursor.fetchmany(int(max_rows) + 1)
            truncated = len(rows) > int(max_rows)
            if truncated:
                rows = rows[: int(max_rows)]

            return {
                "ok": True,
                "results": rows,
                "truncated": bool(truncated),
                "max_rows": int(max_rows),
                "row_count": int(len(rows)),
                "error": None,
            }

    except psycopg2.Error as exc:
        sqlstate = getattr(exc, "pgcode", None)
        retryable = bool(sqlstate in _RETRYABLE_SQLSTATES)
        logger.warning("sql_execution_failed", sqlstate=sqlstate, exc_info=True)
        return {
            "ok": False,
            "results": [],
            "truncated": False,
            "max_rows": int(max_rows),
            "row_count": 0,
            "error": {
                "kind": "sql_error",
                "message": str(exc),
                "retryable": retryable,
                "sqlstate": sqlstate,
            },
        }

    except Exception as exc:
        logger.exception("sql_execution_failed")
        return {
            "ok": False,
            "results": [],
            "truncated": False,
            "max_rows": int(max_rows),
            "row_count": 0,
            "error": {
                "kind": "internal_error",
                "message": str(exc),
                "retryable": False,
                "sqlstate": None,
            },
        }

    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            logger.warning("database_close_failed", exc_info=True)


def fetch_time_scale_data_multi(
    table_names: List[str],
    time_index_name: str,
    connection_uri: str,
    *,
    limit: int = 1000,
    offset: int = 0,
    great_or_equal: bool = True,
    less_or_equal: bool = True,
    filter_by_unique_identifier: bool = False,
    unique_identifier_range_map: Optional[Dict[str, Dict[str, Union[int, float, datetime.datetime]]]] = None,
    start_date: Optional[Union[datetime.datetime, int, float]] = None,
    end_date: Optional[Union[datetime.datetime, int, float]] = None,
    unique_identifier_list: Optional[List[str]] = None,
) -> Dict[str, Any]:
    # Multi-table fetch remains unique_identifier-specific. Single-table
    # range/last-observation paths now receive normalized
    # dimension filters before reaching backend operations.
    if not table_names:
        return {
            "results": [],
            "limit": limit,
            "offset": offset,
            "returned_count": 0,
            "next_offset": None,
        }

    try:
        with closing(psycopg2.connect(connection_uri)) as conn, conn:
            with conn.cursor() as cur:
                if unique_identifier_range_map:
                    query, params = _build_query_with_range_map(
                        table_names=table_names,
                        time_index_name=time_index_name,
                        unique_identifier_range_map=unique_identifier_range_map,
                        limit=limit,
                        offset=offset,
                        filter_by_unique_identifier=filter_by_unique_identifier,
                    )
                else:
                    query, params = _build_query_with_global_filters(
                        table_names=table_names,
                        time_index_name=time_index_name,
                        start_date=start_date,
                        end_date=end_date,
                        unique_identifier_list=unique_identifier_list,
                        great_or_equal=great_or_equal,
                        less_or_equal=less_or_equal,
                        limit=limit,
                        offset=offset,
                        filter_by_unique_identifier=filter_by_unique_identifier,
                    )

                cur.execute(query, params)
                rows = cur.fetchall()
                colnames = [desc[0] for desc in cur.description]

        results: List[Dict[str, Any]] = []
        for row in rows:
            record = dict(zip(colnames, row))
            if isinstance(record.get("data"), str):
                try:
                    record["data"] = json.loads(record["data"])
                except json.JSONDecodeError:
                    pass
            results.append(record)

        returned_count = len(results)
        next_offset = offset + limit if returned_count == limit else None

        return {
            "results": results,
            "limit": limit,
            "offset": offset,
            "returned_count": returned_count,
            "next_offset": next_offset,
        }

    except Exception as exc:
        logger.error("Error retrieving data.", exc_info=True)
        return {"error": f"Error retrieving data: {str(exc)}"}


def _build_query_with_range_map(
    table_names: List[str],
    time_index_name: str,
    unique_identifier_range_map,
    limit: int,
    offset: int,
    filter_by_unique_identifier: bool,
    *,
    seek_after: Optional[Tuple[datetime.datetime, str, str]] = None,
    emit_json: bool = True,
) -> Tuple[sql.SQL, List[Any]]:
    ids, starts, ends = _normalize_range_map(unique_identifier_range_map)
    per_table_k = limit + (offset or 0) if not seek_after else limit
    idrng_inline = sql.SQL(
        "(SELECT * FROM unnest(%s::text[], %s::timestamptz[], %s::timestamptz[]) "
        " AS t(unique_identifier, start_ts, end_ts)) AS idr"
    )

    order_cols = _build_order_clause(filter_by_unique_identifier)
    selects = []
    params: List[Any] = []

    for table_name in table_names:
        tbl_ident = _qualified_identifier(table_name)
        tidx = sql.Identifier(time_index_name)
        where_clauses = [
            sql.SQL("idr.unique_identifier = r.unique_identifier"),
            sql.SQL("(idr.start_ts IS NULL OR r.{tidx} >= idr.start_ts)").format(
                tidx=tidx
            ),
            sql.SQL("(idr.end_ts   IS NULL OR r.{tidx} <= idr.end_ts)").format(
                tidx=tidx
            ),
        ]
        if seek_after is not None:
            where_clauses.append(_seek_predicate_for_table(time_index_name, table_name))

        payload = sql.SQL("to_jsonb(r)") if emit_json else sql.SQL("NULL::jsonb")
        branch = sql.SQL(
            "SELECT {src} AS source_table, "
            "       r.unique_identifier, "
            "       r.{tidx} AS time_index, "
            "       {payload} AS data "
            "  FROM {tbl} r "
            "  JOIN {idr} ON {joinpred} "
            " ORDER BY r.{tidx} ASC, r.unique_identifier ASC "
            " LIMIT %s"
        ).format(
            src=sql.Literal(table_name),
            tidx=tidx,
            payload=payload,
            tbl=tbl_ident,
            idr=idrng_inline,
            joinpred=sql.SQL(" AND ").join(where_clauses),
        )

        selects.append(branch)
        params.extend([ids, starts, ends])
        if seek_after is not None:
            last_time, last_uid, last_src = seek_after
            params.extend([last_time, last_time, last_uid, last_time, last_uid, last_src])
        params.append(per_table_k)

    union_all = sql.SQL(" UNION ALL ").join(selects)
    outer_offset = 0 if seek_after is not None else offset
    full = sql.SQL(
        "SELECT * FROM ( {union} ) AS unioned "
        "ORDER BY {order_cols} "
        "LIMIT %s OFFSET %s"
    ).format(union=union_all, order_cols=order_cols)

    params.extend([limit, outer_offset])
    return full, params


def _seek_predicate_for_table(time_index_name: str, table_name: str) -> sql.SQL:
    tidx = sql.Identifier(time_index_name)
    return sql.SQL(
        "("
        "  r.{tidx} > %s "
        "  OR (r.{tidx} = %s AND r.unique_identifier > %s) "
        "  OR (r.{tidx} = %s AND r.unique_identifier = %s AND {src} > %s) "
        ")"
    ).format(tidx=tidx, src=sql.Literal(table_name))


def _build_query_with_global_filters(
    table_names: List[str],
    time_index_name: str,
    start_date,
    end_date,
    unique_identifier_list: Optional[List[str]],
    great_or_equal: bool,
    less_or_equal: bool,
    limit: int,
    offset: int,
    filter_by_unique_identifier: bool,
    *,
    seek_after: Optional[Tuple[datetime.datetime, str, str]] = None,
    emit_json: bool = True,
) -> Tuple[sql.SQL, List[Any]]:
    ge_op = sql.SQL(">=") if great_or_equal else sql.SQL(">")
    le_op = sql.SQL("<=") if less_or_equal else sql.SQL("<")
    per_table_k = limit + (offset or 0) if not seek_after else limit
    fc_inline = sql.SQL("(SELECT %s AS start_ts, %s AS end_ts, %s::text[] AS uids) AS fc")
    order_cols = _build_order_clause(filter_by_unique_identifier)
    selects = []
    params: List[Any] = []

    for table_name in table_names:
        tbl_ident = _qualified_identifier(table_name)
        tidx = sql.Identifier(time_index_name)
        where_clauses = [
            sql.SQL("(fc.start_ts IS NULL OR r.{tidx} {ge} fc.start_ts)").format(
                tidx=tidx,
                ge=ge_op,
            ),
            sql.SQL("(fc.end_ts   IS NULL OR r.{tidx} {le} fc.end_ts)").format(
                tidx=tidx,
                le=le_op,
            ),
            sql.SQL("(fc.uids     IS NULL OR r.unique_identifier = ANY(fc.uids))"),
        ]

        if seek_after is not None:
            where_clauses.append(_seek_predicate_for_table(time_index_name, table_name))

        payload = sql.SQL("to_jsonb(r)") if emit_json else sql.SQL("NULL::jsonb")
        branch = sql.SQL(
            "SELECT {src} AS source_table, "
            "       r.unique_identifier, "
            "       r.{tidx} AS time_index, "
            "       {payload} AS data "
            "  FROM {tbl} r "
            "  CROSS JOIN {fc} "
            " WHERE {where} "
            " ORDER BY r.{tidx} ASC, r.unique_identifier ASC "
            " LIMIT %s"
        ).format(
            src=sql.Literal(table_name),
            tidx=tidx,
            payload=payload,
            tbl=tbl_ident,
            fc=fc_inline,
            where=sql.SQL(" AND ").join(where_clauses),
        )

        selects.append(branch)
        params.extend([start_date, end_date, unique_identifier_list])
        if seek_after is not None:
            last_time, last_uid, last_src = seek_after
            params.extend([last_time, last_time, last_uid, last_time, last_uid, last_src])
        params.append(per_table_k)

    union_all = sql.SQL(" UNION ALL ").join(selects)
    outer_offset = 0 if seek_after is not None else offset
    full = sql.SQL(
        "SELECT * FROM ( {union} ) AS unioned "
        "ORDER BY {order_cols} "
        "LIMIT %s OFFSET %s"
    ).format(union=union_all, order_cols=order_cols)

    params.extend([limit, outer_offset])
    return full, params


def _select_for_table_with_idranges(table_name: str, time_index_name: str) -> sql.SQL:
    tbl_ident = _qualified_identifier(table_name)
    time_idx_ident = sql.Identifier(time_index_name)
    return sql.SQL(
        "SELECT {src} AS source_table, "
        "       (r.unique_identifier)::text AS unique_identifier, "
        "       (r.{tidx})::timestamptz AS time_index, "
        "       to_jsonb(r) AS data "
        "  FROM {tbl} AS r "
        " WHERE EXISTS ("
        "       SELECT 1 FROM idranges t "
        "        WHERE t.unique_identifier = r.unique_identifier::text "
        "          AND (t.start_ts IS NULL OR r.{tidx}::timestamptz >= t.start_ts) "
        "          AND (t.end_ts   IS NULL OR r.{tidx}::timestamptz <= t.end_ts)"
        " )"
    ).format(src=sql.Literal(table_name), tidx=time_idx_ident, tbl=tbl_ident)


def _select_for_table_with_filter_cfg(
    table_name: str,
    time_index_name: str,
    great_or_equal: bool,
    less_or_equal: bool,
) -> sql.SQL:
    tbl_ident = _qualified_identifier(table_name)
    time_idx_ident = sql.Identifier(time_index_name)
    ge_op = sql.SQL(">=") if great_or_equal else sql.SQL(">")
    le_op = sql.SQL("<=") if less_or_equal else sql.SQL("<")
    return sql.SQL(
        "SELECT {src} AS source_table, "
        "       (r.unique_identifier)::text AS unique_identifier, "
        "       (r.{tidx})::timestamptz AS time_index, "
        "       to_jsonb(r) AS data "
        "  FROM {tbl} AS r "
        "  CROSS JOIN filter_cfg fc "
        " WHERE (fc.start_ts IS NULL OR r.{tidx} {ge} fc.start_ts) "
        "   AND (fc.end_ts   IS NULL OR r.{tidx} {le} fc.end_ts) "
        "   AND (fc.uids     IS NULL OR r.unique_identifier::text = ANY(fc.uids))"
    ).format(
        src=sql.Literal(table_name),
        tidx=time_idx_ident,
        tbl=tbl_ident,
        ge=ge_op,
        le=le_op,
    )


def _build_order_clause(filter_by_unique_identifier: bool) -> sql.SQL:
    parts = [sql.SQL("time_index ASC")]
    if filter_by_unique_identifier:
        parts.append(sql.SQL("unique_identifier ASC"))
    parts.append(sql.SQL("source_table ASC"))
    return sql.SQL(", ").join(parts)


def _qualified_identifier(name: str) -> sql.SQL:
    parts = [part for part in name.split(".") if part]
    if not parts:
        raise ValueError("Empty identifier.")
    return sql.SQL(".").join(sql.Identifier(part) for part in parts)


def _to_timestamptz(
    value: Optional[Union[datetime.datetime, int, float]],
) -> Optional[datetime.datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc)
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=datetime.timezone.utc)
        return value.astimezone(datetime.timezone.utc)
    raise TypeError(f"Unsupported datetime-like value: {type(value)}")


_DIMENSION_RANGE_START_OPERATORS = frozenset({">", ">="})
_DIMENSION_RANGE_END_OPERATORS = frozenset({"<", "<="})


def _validated_dimension_range_operator(
    value: Any,
    *,
    allowed: frozenset[str],
    field_name: str,
) -> sql.SQL:
    if value not in allowed:
        raise ValueError(
            f"{field_name} must be one of: {', '.join(sorted(allowed))}."
        )
    return sql.SQL(value)


def _aliased_column(table_alias: str, column_name: str) -> sql.Composed:
    return sql.SQL("{alias}.{column}").format(
        alias=sql.Identifier(table_alias),
        column=sql.Identifier(column_name),
    )


def _complete_coordinate_values(
    coordinate: Any,
    *,
    index_dimension_names: Sequence[str],
    field_name: str,
) -> list[Any]:
    if not isinstance(coordinate, Mapping):
        raise ValueError(f"{field_name} must be an object.")
    expected_dimensions = set(index_dimension_names)
    provided_dimensions = set(coordinate)
    if provided_dimensions != expected_dimensions:
        missing = sorted(expected_dimensions - provided_dimensions)
        extra = sorted(provided_dimensions - expected_dimensions)
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unknown " + ", ".join(extra))
        raise ValueError(f"{field_name} is incomplete ({'; '.join(details)}).")
    return [coordinate[dimension_name] for dimension_name in index_dimension_names]


def _coordinate_predicate(
    *,
    table_alias: str,
    index_dimension_names: Sequence[str],
) -> sql.Composable:
    if not index_dimension_names:
        return sql.SQL("TRUE")
    return sql.SQL("(") + sql.SQL(" AND ").join(
        sql.SQL("{column} = %s").format(
            column=_aliased_column(table_alias, dimension_name)
        )
        for dimension_name in index_dimension_names
    ) + sql.SQL(")")


def _time_bound_predicate(
    *,
    table_alias: str,
    time_index_name: str,
    operator: sql.SQL,
) -> sql.Composable:
    return (
        sql.SQL("{column} {operator} ").format(
            column=_aliased_column(table_alias, time_index_name),
            operator=operator,
        )
        + sql.Placeholder()
        + sql.SQL("::timestamptz")
    )


def _build_dimension_query_predicates(
    *,
    table_alias: str,
    time_index_name: str,
    index_dimension_names: Sequence[str],
    start_date: Optional[Union[datetime.datetime, int, float]] = None,
    end_date: Optional[Union[datetime.datetime, int, float]] = None,
    great_or_equal: bool = True,
    less_or_equal: bool = True,
    dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
    index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
    dimension_range_map: Optional[Sequence[Mapping[str, Any]]] = None,
) -> tuple[list[sql.Composable], list[Any]]:
    """Build one intersected, parameterized predicate set for time-index reads."""

    dimensions = list(index_dimension_names or [])
    filters: list[sql.Composable] = []
    params: list[Any] = []

    if start_date is not None:
        filters.append(
            _time_bound_predicate(
                table_alias=table_alias,
                time_index_name=time_index_name,
                operator=sql.SQL(">=") if great_or_equal else sql.SQL(">"),
            )
        )
        params.append(_to_timestamptz(start_date))
    if end_date is not None:
        filters.append(
            _time_bound_predicate(
                table_alias=table_alias,
                time_index_name=time_index_name,
                operator=sql.SQL("<=") if less_or_equal else sql.SQL("<"),
            )
        )
        params.append(_to_timestamptz(end_date))

    for dimension_name, values in (dimension_filters or {}).items():
        if not values:
            continue
        if dimension_name not in dimensions:
            raise ValueError(f"Unknown index dimension '{dimension_name}'.")
        filters.append(
            sql.SQL("{column} = ANY(%s)").format(
                column=_aliased_column(table_alias, dimension_name)
            )
        )
        params.append(list(values))

    coordinates = list(index_coordinates or [])
    if coordinates:
        coordinate_clauses = []
        for position, coordinate in enumerate(coordinates):
            params.extend(
                _complete_coordinate_values(
                    coordinate,
                    index_dimension_names=dimensions,
                    field_name=f"index_coordinates[{position}]",
                )
            )
            coordinate_clauses.append(
                _coordinate_predicate(
                    table_alias=table_alias,
                    index_dimension_names=dimensions,
                )
            )
        filters.append(
            sql.SQL("(") + sql.SQL(" OR ").join(coordinate_clauses) + sql.SQL(")")
        )

    range_clauses = []
    for position, range_entry in enumerate(dimension_range_map or []):
        if not isinstance(range_entry, Mapping):
            raise ValueError(f"dimension_range_map[{position}] must be an object.")
        coordinate_values = _complete_coordinate_values(
            range_entry.get("coordinate"),
            index_dimension_names=dimensions,
            field_name=f"dimension_range_map[{position}].coordinate",
        )
        start_operator = _validated_dimension_range_operator(
            range_entry.get("start_date_operand", ">="),
            allowed=_DIMENSION_RANGE_START_OPERATORS,
            field_name="start_date_operand",
        )
        end_operator = _validated_dimension_range_operator(
            range_entry.get("end_date_operand", "<="),
            allowed=_DIMENSION_RANGE_END_OPERATORS,
            field_name="end_date_operand",
        )
        descriptor_clauses = [
            _coordinate_predicate(
                table_alias=table_alias,
                index_dimension_names=dimensions,
            )
        ]
        params.extend(coordinate_values)
        if range_entry.get("start_date") is not None:
            descriptor_clauses.append(
                _time_bound_predicate(
                    table_alias=table_alias,
                    time_index_name=time_index_name,
                    operator=start_operator,
                )
            )
            params.append(_to_timestamptz(range_entry["start_date"]))
        if range_entry.get("end_date") is not None:
            descriptor_clauses.append(
                _time_bound_predicate(
                    table_alias=table_alias,
                    time_index_name=time_index_name,
                    operator=end_operator,
                )
            )
            params.append(_to_timestamptz(range_entry["end_date"]))
        range_clauses.append(
            sql.SQL("(") + sql.SQL(" AND ").join(descriptor_clauses) + sql.SQL(")")
        )
    if range_clauses:
        filters.append(
            sql.SQL("(") + sql.SQL(" OR ").join(range_clauses) + sql.SQL(")")
        )

    return filters, params


def _normalize_range_map(
    range_map: Dict[str, Dict[str, Union[int, float, datetime.datetime]]]
) -> Tuple[List[str], List[Optional[datetime.datetime]], List[Optional[datetime.datetime]]]:
    ids: List[str] = []
    starts: List[Optional[datetime.datetime]] = []
    ends: List[Optional[datetime.datetime]] = []

    for uid, span in range_map.items():
        ids.append(uid)
        start = _to_timestamptz(span.get("start_date")) if span else None
        end = _to_timestamptz(span.get("end_date")) if span else None
        starts.append(start)
        ends.append(end)

    return ids, starts, ends


_DEFAULT_FETCH_SIZE = 1000
_STATEMENT_TIMEOUT_MS = 45000
_TIME_COL_TYPE2 = "time_index"
_ID_COL_TYPE2 = "unique_identifier"


def _qual_table(table_name: str) -> sql.Composable:
    parts = [part for part in table_name.split(".") if part]
    if len(parts) == 1:
        return sql.Identifier(parts[0])
    return sql.SQL(".").join(map(sql.Identifier, [parts[-2], parts[-1]]))


def _dedup_keep_order(seq: Sequence[Any]) -> List[Any]:
    seen = set()
    out = []
    for item in seq:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def get_last_row_type1(
    table_name: str,
    connection_uri: str,
    time_index_name: str = _TIME_COL_TYPE2,
) -> Optional[Mapping[str, Any]]:
    tbl = _qual_table(table_name)
    query = sql.SQL("SELECT * FROM {tbl} ORDER BY {ts} DESC LIMIT 1").format(
        tbl=tbl,
        ts=sql.Identifier(time_index_name),
    )

    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        conn.set_session(readonly=True)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (_STATEMENT_TIMEOUT_MS,))
            cur.execute(query)
            row = cur.fetchone()
            return dict(row) if row else None


def get_last_rows_type2(
    table_name: str,
    connection_uri: str,
    unique_identifiers: Optional[Sequence[Any]],
) -> List[Mapping[str, Any]]:
    # Old two-index helper. Generic code should use
    # get_last_rows_by_index_dimensions().
    if unique_identifiers is None:
        raise Exception("missing filter")
    tbl = _qual_table(table_name)
    ids_filter = _dedup_keep_order(unique_identifiers)

    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        conn.set_session(readonly=True)
        with conn.cursor() as ctrl:
            ctrl.execute("SET LOCAL statement_timeout = %s", (_STATEMENT_TIMEOUT_MS,))

        rows: List[Mapping[str, Any]] = []
        with conn.cursor(name="last_per_id_stream", cursor_factory=RealDictCursor) as cur:
            if ids_filter is None:
                query = sql.SQL(
                    """
                    SELECT DISTINCT ON ({id}) *
                    FROM {tbl}
                    ORDER BY {id}, {ts} DESC
                    """
                ).format(
                    id=sql.Identifier(_ID_COL_TYPE2),
                    ts=sql.Identifier(_TIME_COL_TYPE2),
                    tbl=tbl,
                )
                cur.execute(query)
            else:
                placeholders = sql.SQL(",").join(sql.SQL("(%s)") for _ in ids_filter)
                query = sql.SQL(
                    """
                    WITH ids(uid) AS (VALUES {values})
                    SELECT out.*
                    FROM ids
                    JOIN LATERAL (
                        SELECT *
                        FROM {tbl} t
                        WHERE t.{id} = ids.uid
                        ORDER BY t.{ts} DESC
                        LIMIT 1
                    ) AS out ON TRUE
                    ORDER BY ids.uid
                    """
                ).format(
                    values=placeholders,
                    tbl=tbl,
                    id=sql.Identifier(_ID_COL_TYPE2),
                    ts=sql.Identifier(_TIME_COL_TYPE2),
                )
                cur.execute(query, list(ids_filter))

            while True:
                batch = cur.fetchmany(_DEFAULT_FETCH_SIZE)
                if not batch:
                    break
                rows.extend(batch)

        return rows


def get_last_rows_by_index_dimensions(
    table_name: str,
    connection_uri: str,
    index_dimension_names: Sequence[str],
    dimension_filters: Optional[Mapping[str, Sequence[Any]]] = None,
    index_coordinates: Optional[Sequence[Mapping[str, Any]]] = None,
    dimension_range_map: Optional[Sequence[Mapping[str, Any]]] = None,
    time_index_name: str = _TIME_COL_TYPE2,
) -> List[Mapping[str, Any]]:
    dimensions = list(index_dimension_names or [])
    tbl = _qual_table(table_name)
    where_clauses, params = _build_dimension_query_predicates(
        table_alias="t",
        time_index_name=time_index_name,
        index_dimension_names=dimensions,
        dimension_filters=dimension_filters,
        index_coordinates=index_coordinates,
        dimension_range_map=dimension_range_map,
    )
    where_sql = (
        sql.SQL("WHERE ") + sql.SQL(" AND ").join(where_clauses)
        if where_clauses
        else sql.SQL("")
    )

    if dimensions:
        query = sql.SQL(
            "SELECT DISTINCT ON ({distinct_cols}) * "
            "FROM {tbl} t "
            "{where_sql} "
            "ORDER BY {order_cols}, {time_index} DESC"
        ).format(
            distinct_cols=sql.SQL(", ").join(
                sql.SQL("t.") + sql.Identifier(dimension_name)
                for dimension_name in dimensions
            ),
            tbl=tbl,
            where_sql=where_sql,
            order_cols=sql.SQL(", ").join(
                sql.SQL("t.") + sql.Identifier(dimension_name)
                for dimension_name in dimensions
            ),
            time_index=sql.SQL("t.") + sql.Identifier(time_index_name),
        )
    else:
        query = sql.SQL(
            "SELECT * FROM {tbl} t {where_sql} "
            "ORDER BY {time_index} DESC LIMIT 1"
        ).format(
            tbl=tbl,
            where_sql=where_sql,
            time_index=sql.SQL("t.") + sql.Identifier(time_index_name),
        )

    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        conn.set_session(readonly=True)
        with conn.cursor() as ctrl:
            ctrl.execute("SET LOCAL statement_timeout = %s", (_STATEMENT_TIMEOUT_MS,))

        rows: List[Mapping[str, Any]] = []
        with conn.cursor(name="last_per_index_coordinate_stream", cursor_factory=RealDictCursor) as cur:
            cur.execute(query, params)

            while True:
                batch = cur.fetchmany(_DEFAULT_FETCH_SIZE)
                if not batch:
                    break
                rows.extend(dict(row) for row in batch)

        return rows


# Neutral PostgreSQL names for new code. Old names stay importable from
# timescaledb.py and this module for compatibility.
fetch_postgresql_time_indexed_data = fetch_time_scale_data
fetch_postgresql_raw_query = fetch_time_scale_raw_query
fetch_postgresql_time_indexed_data_multi = fetch_time_scale_data_multi
bulk_update_time_indexed_table = direct_table_update
snapshot_database_usage = snapshot_postgresql_database_usage
