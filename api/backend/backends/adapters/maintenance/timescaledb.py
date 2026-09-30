"""Local backend port of Connections timescaledb operations.

These helpers are internal. HTTP callers must authorize catalog scope and resolve
the selected DataSource and its storage access mode before calling them.
"""

import datetime
import json
import time
from contextlib import closing
from typing import Any, Optional, Union

import pandas as pd
import psycopg2
import structlog
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from .postgresql import (
    DB_USAGE_SNAPSHOT_TABLE,
    DTYPES_MAP_TO_POSTGRES,
    PostgreSQLOperations,
    UnsupportedColumnTypeError,
    _build_order_clause,
    _build_query_with_global_filters,
    _build_query_with_range_map,
    _dedup_keep_order,
    _default_postgresql_schema,
    _normalize_database_status_value,
    _normalize_range_map,
    _qual_table,
    _qualified_identifier,
    _quote_pg_identifier,
    _seek_predicate_for_table,
    _select_for_table_with_filter_cfg,
    _select_for_table_with_idranges,
    _to_timestamptz,
    _to_utc_datetime,
    _to_utc_timestamp,
    bulk_update_time_indexed_table,
    direct_table_update,
    ensure_database_usage_snapshot_table,
    execute_query,
    execute_query_as_df,
    fetch_postgresql_raw_query,
    fetch_postgresql_time_indexed_data,
    fetch_postgresql_time_indexed_data_multi,
    fetch_time_scale_data,
    fetch_time_scale_data_multi,
    fetch_time_scale_raw_query,
    fetch_time_scale_tail_data,
    get_database_total_size_gib,
    get_database_usage_stats,
    get_last_row_type1,
    get_last_rows_type2,
    get_postgresql_database_status,
    insert_database_usage_snapshot,
    snapshot_postgresql_database_usage,
    str_to_datetime,
)

logger = structlog.get_logger()
_normalize_timescaledb_status_value = _normalize_database_status_value


def add_compression_policy(
    connection_uri: str,
    table_name: str,
    compress_after: str,
    is_hypertable=True,
    initial_start: Union[str, None] = None,
    schedule_interval: Union[str, None] = None,
    timezone: Union[str, None] = None,
    schema_name: Optional[str] = None,
):
    schema_name = _default_postgresql_schema(schema_name)
    qualified_table_regclass = f'"{schema_name}"."{table_name}"'
    if is_hypertable is True:
        compression_alter_table = sql.SQL(
            "ALTER TABLE {} SET (timescaledb.compress)"
        ).format(sql.Identifier(schema_name, table_name))
        compression_exist = (
            "SELECT * FROM timescaledb_information.compression_settings "
            "WHERE hypertable_schema = %s AND hypertable_name = %s"
        )
    else:
        compression_alter_table = sql.SQL(
            "ALTER MATERIALIZED VIEW {} SET (timescaledb.compress = true)"
        ).format(sql.Identifier(schema_name, table_name))
        compression_exist = (
            "SELECT * FROM ("
            "SELECT show_policies::jsonb->>'policy_name' AS policy_name "
            "FROM timescaledb_experimental.show_policies(%s::regclass)"
            ") s WHERE policy_name = 'policy_compression'"
        )

    compression_build_table = (
        "SELECT add_compression_policy(%s::regclass, %s::interval,"
    )
    compression_build_params = [qualified_table_regclass, compress_after]
    if schedule_interval is not None:
        compression_build_table += " schedule_interval => %s::interval, "
        compression_build_params.append(schedule_interval)
    if initial_start is not None:
        compression_build_table += " initial_start => %s::timestamptz, "
        compression_build_params.append(initial_start)
    if timezone is not None:
        compression_build_table += " timezone => %s, "
        compression_build_params.append(timezone)
    compression_build_table += " if_not_exists => TRUE) "

    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        with conn.cursor() as cursor:
            if is_hypertable is True:
                cursor.execute(compression_exist, [schema_name, table_name])
            else:
                cursor.execute(compression_exist, [qualified_table_regclass])
            exists = cursor.fetchall()
            if len(exists) > 0:
                cursor.execute(
                    "SELECT remove_compression_policy(%s::regclass);",
                    [qualified_table_regclass],
                )
                time.sleep(2)
                removed = cursor.fetchone()
                logger.info(
                    "removed compression policy",
                    schema=schema_name,
                    table=table_name,
                    result=removed,
                )
            else:
                cursor.execute(compression_alter_table)
                logger.info(
                    "added compression policy",
                    schema=schema_name,
                    table=table_name,
                    status=cursor.statusmessage,
                )

            conn.commit()
            time.sleep(2)
            cursor.execute(compression_build_table, compression_build_params)
            logger.info(
                "built compression on existing chunks",
                schema=schema_name,
                table=table_name,
                status=cursor.statusmessage,
            )


def add_retention_policy(
    table_name: str,
    drop_after: Union[str, None],
    is_hypertable: bool,
    initial_start: Union[str, None] = None,
    timezone: Union[str, None] = None,
    schedule_interval: Union[str, None] = None,
    connection_uri: Union[str, None] = None,
    schema_name: Optional[str] = None,
):
    schema_name = _default_postgresql_schema(schema_name)
    qualified_table_regclass = f'"{schema_name}"."{table_name}"'
    if is_hypertable:
        query_exist = (
            "SELECT * FROM timescaledb_information.jobs "
            "WHERE hypertable_schema = %s "
            "AND hypertable_name = %s "
            "AND proc_name = 'policy_retention'"
        )
    else:
        query_exist = f"""SELECT *
                              FROM timescaledb_information.jobs
                              WHERE hypertable_name = (
                               SELECT materialization_hypertable_name FROM timescaledb_information.continuous_aggregates
                                WHERE view_name='{table_name}'
                              )
                              AND proc_name = 'policy_retention'"""

    existing_connection = globals().get("ts_data_connection")
    if connection_uri is None and existing_connection is None:
        raise ValueError("connection_uri is required to update retention policies.")

    def _apply_retention_policy(conn):
        with conn.cursor() as cursor:
            if is_hypertable:
                cursor.execute(query_exist, [schema_name, table_name])
            else:
                cursor.execute(query_exist)
            exists = cursor.fetchall()

            if len(exists) > 0:
                cursor.execute(
                    "SELECT remove_retention_policy(%s::regclass);",
                    [qualified_table_regclass],
                )
                time.sleep(1)

            if drop_after is not None:
                retention_query = (
                    "SELECT add_retention_policy(%s::regclass, %s::interval,"
                )
                retention_params = [qualified_table_regclass, drop_after]
                if schedule_interval is not None:
                    retention_query += " schedule_interval => %s::interval, "
                    retention_params.append(schedule_interval)
                if initial_start is not None:
                    retention_query += " initial_start => %s::timestamptz, "
                    retention_params.append(initial_start)
                if timezone is not None:
                    retention_query += " timezone => %s, "
                    retention_params.append(timezone)
                retention_query += " if_not_exists => TRUE )"
                cursor.execute(retention_query, retention_params)
                time.sleep(1)

    if connection_uri is not None:
        with closing(psycopg2.connect(connection_uri)) as conn, conn:
            _apply_retention_policy(conn)
    else:
        _apply_retention_policy(existing_connection)


def get_compression_details(
    table_name: str,
    connection_uri: str,
    *,
    schema_name: Optional[str] = None,
):
    schema_name = _default_postgresql_schema(schema_name)
    compression_status_query = (
        "SELECT * FROM timescaledb_information.compression_settings "
        "WHERE hypertable_schema = %s AND hypertable_name = %s"
    )
    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        with conn.cursor() as cursor:
            cursor.execute(compression_status_query, [schema_name, table_name])
            return cursor.fetchall()


def get_compression_delta(
    connection_uri: str,
    table_name: str,
    *,
    schema_name: Optional[str] = None,
) -> pd.Timedelta:
    schema_name = _default_postgresql_schema(schema_name)
    compression_status_query = (
        "SELECT * FROM timescaledb_information.jobs "
        "WHERE hypertable_schema = %s AND hypertable_name = %s"
    )
    compression_details = execute_query_as_df(
        connection_uri=connection_uri,
        query=compression_status_query,
        params=[schema_name, table_name],
    )
    if compression_details.empty:
        return pd.Timedelta(0)

    config = compression_details.iloc[0]["config"]
    if isinstance(config, str):
        config = json.loads(config)
    compress_delta = config["compress_after"]
    return pd.Timedelta(compress_delta)


def decompress_table_in_range(
    connection_uri,
    table_name,
    start_date: datetime.datetime,
    end_date: datetime.datetime,
    schema_name: Optional[str] = None,
):
    schema_name = _default_postgresql_schema(schema_name)
    query = f"""SELECT c.chunk_schema, c.chunk_name ,c.range_end ,c.range_start,stats.compression_status
                       FROM chunk_compression_stats('{table_name}')
                       as stats inner join timescaledb_information.chunks c on c.chunk_name=stats.chunk_name
                       WHERE c.hypertable_schema = %s
                         AND c.hypertable_name = %s
                         AND stats.compression_status='Compressed'
                                                                  """
    chunks_df = execute_query_as_df(
        query=query,
        connection_uri=connection_uri,
        params=[schema_name, table_name],
    )

    chunks_df = chunks_df[chunks_df.range_start <= end_date]
    chunks_df = chunks_df[chunks_df.range_end >= start_date]

    if chunks_df.shape[0] == 0:
        return None

    for _, chunk_data in chunks_df.iterrows():
        with closing(psycopg2.connect(connection_uri)) as conn, conn:
            with conn.cursor() as cursor:
                if chunk_data["compression_status"] == "Compressed":
                    tmp_query = (
                        f"SELECT decompress_chunk('{chunk_data['chunk_schema']}."
                        f"{chunk_data['chunk_name']}', true)"
                    )
                    try:
                        cursor.execute(tmp_query)
                        cursor.fetchall()
                    except psycopg2.DatabaseError as exc:
                        if " is already decompressed" not in str(exc):
                            raise
                    time.sleep(1)


def get_next_scheduled_compression_job(
    table_name: str,
    connection_uri: str,
    *,
    schema_name: Optional[str] = None,
):
    schema_name = _default_postgresql_schema(schema_name)
    query = """
    SELECT
      j.job_id,
      j.schedule_interval,
      js.last_run_started_at,
      js.last_successful_finish,
      js.next_start
    FROM
      timescaledb_information.jobs   AS j
      JOIN timescaledb_information.job_stats AS js USING (job_id)
    WHERE
      j.proc_name = 'policy_compression'
      AND j.hypertable_schema = %s
      AND j.hypertable_name = %s
      AND j.scheduled = TRUE
    ORDER BY
      js.next_start ASC
    LIMIT 1;
    """
    with closing(psycopg2.connect(connection_uri)) as conn, conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query, (schema_name, table_name))
            return cur.fetchone()


def get_timescaledb_extension_status(
    connection_uri: str,
    *,
    schema_name: Optional[str] = None,
    connect_fn=None,
) -> dict[str, Any]:
    schema_name = _default_postgresql_schema(schema_name)
    connect_fn = connect_fn or psycopg2.connect

    with closing(connect_fn(connection_uri)) as conn, conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_extension
                    WHERE extname = 'timescaledb'
                ) AS installed
                """
            )
            extension_row = cur.fetchone() or {}
            timescaledb_installed = bool(extension_row.get("installed"))

            compression_rows = []
            job_rows = []
            if timescaledb_installed:
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'timescaledb_information'
                      AND table_name = 'job_stats'
                    """
                )
                job_stats_columns = {
                    row["column_name"]
                    for row in (cur.fetchall() or [])
                    if row.get("column_name")
                }

                def _job_stats_select(column_name: str) -> str:
                    if column_name in job_stats_columns:
                        return f"js.{column_name} AS {column_name}"
                    return f"NULL AS {column_name}"

                cur.execute(
                    """
                    SELECT hypertable_name
                    FROM timescaledb_information.compression_settings
                    WHERE hypertable_schema = %s
                    ORDER BY hypertable_name
                    """,
                    [schema_name],
                )
                compression_rows = cur.fetchall() or []

                jobs_query = f"""
                    SELECT
                        j.job_id,
                        j.application_name,
                        j.proc_name,
                        j.hypertable_schema,
                        j.hypertable_name,
                        j.schedule_interval,
                        j.scheduled,
                        j.config,
                        {_job_stats_select("job_status")},
                        {_job_stats_select("last_run_status")},
                        {_job_stats_select("last_run_started_at")},
                        {_job_stats_select("last_successful_finish")},
                        {_job_stats_select("next_start")},
                        {_job_stats_select("last_run_duration")},
                        {_job_stats_select("total_runs")},
                        {_job_stats_select("total_failures")}
                    FROM timescaledb_information.jobs AS j
                    LEFT JOIN timescaledb_information.job_stats AS js USING (job_id)
                    ORDER BY js.next_start ASC NULLS LAST, j.job_id ASC
                """
                cur.execute(jobs_query)
                job_rows = cur.fetchall() or []

    tables_with_compression = sorted(
        {
            row["hypertable_name"]
            for row in compression_rows
            if row.get("hypertable_name")
        }
    )
    tables_with_retention = sorted(
        {
            row["hypertable_name"]
            for row in job_rows
            if row.get("proc_name") == "policy_retention"
            and row.get("hypertable_name")
            and row.get("hypertable_schema") in (None, schema_name)
        }
    )

    jobs = []
    running_jobs_count = 0
    scheduled_jobs_count = 0
    proc_name_counts: dict[str, int] = {}
    for row in job_rows:
        normalized_row = {
            key: _normalize_database_status_value(value)
            for key, value in row.items()
        }
        normalized_status = (
            normalized_row.get("job_status")
            or normalized_row.get("last_run_status")
            or ("scheduled" if normalized_row.get("scheduled") else "paused")
        )
        normalized_row["status"] = normalized_status
        jobs.append(normalized_row)

        if bool(row.get("scheduled")):
            scheduled_jobs_count += 1

        if str(normalized_status).strip().lower() == "running":
            running_jobs_count += 1

        proc_name = str(row.get("proc_name", "") or "").strip()
        if proc_name:
            proc_name_counts[proc_name] = proc_name_counts.get(proc_name, 0) + 1

    upcoming_jobs = [job for job in jobs if job.get("next_start") not in (None, "")]

    return {
        "timescaledb_installed": timescaledb_installed,
        "tables_with_compression": tables_with_compression,
        "tables_with_retention": tables_with_retention,
        "compression_count": len(tables_with_compression),
        "retention_count": len(tables_with_retention),
        "jobs_total_count": len(jobs),
        "jobs_running_count": running_jobs_count,
        "jobs_scheduled_count": scheduled_jobs_count,
        "jobs_by_proc_name": dict(sorted(proc_name_counts.items())),
        "jobs": jobs,
        "upcoming_jobs": upcoming_jobs,
    }


def get_timescaledb_database_status(
    connection_uri: str,
    *,
    database_name: Optional[str] = None,
    schema_name: Optional[str] = None,
) -> dict[str, Any]:
    base_status = get_postgresql_database_status(
        connection_uri,
        database_name=database_name,
        schema_name=schema_name,
        connect_fn=psycopg2.connect,
    )
    extension_status = get_timescaledb_extension_status(
        connection_uri,
        schema_name=schema_name,
        connect_fn=psycopg2.connect,
    )
    return {**base_status, **extension_status}


def convert_usage_snapshot_table_to_hypertable(
    connection_uri: str,
    snapshot_table: str = DB_USAGE_SNAPSHOT_TABLE,
) -> bool:
    conn = None
    try:
        conn = psycopg2.connect(connection_uri)
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT create_hypertable(%s, 'ts', if_not_exists => TRUE, migrate_data => TRUE);
                """,
                (snapshot_table,),
            )
        conn.commit()
        return True
    except psycopg2.Error:
        if conn is not None:
            conn.rollback()
        return False
    finally:
        if conn is not None:
            conn.close()


def snapshot_database_usage(
    connection_uri: str,
    snapshot_table: str = DB_USAGE_SNAPSHOT_TABLE,
) -> None:
    ensure_database_usage_snapshot_table(
        connection_uri=connection_uri,
        snapshot_table=snapshot_table,
    )
    convert_usage_snapshot_table_to_hypertable(
        connection_uri=connection_uri,
        snapshot_table=snapshot_table,
    )
    insert_database_usage_snapshot(
        connection_uri=connection_uri,
        snapshot_table=snapshot_table,
    )


class TimeScaleDBOperations(PostgreSQLOperations):
    def get_database_status(self, *, database_name: Optional[str] = None) -> dict[str, Any]:
        base_status = super().get_database_status(database_name=database_name)
        extension_status = get_timescaledb_extension_status(
            self._get_status_connection_uri(),
            schema_name=getattr(self, "default_schema", None),
            connect_fn=psycopg2.connect,
        )
        return {**base_status, **extension_status}

    def hyper_exist(self, table_name: str):
        all_rows = self.execute_query(
            f"SELECT * FROM _timescaledb_catalog.hypertable WHERE table_name ='{table_name}'"
        )
        return len(all_rows) > 0

    def get_retention_details(self, table_name: str):
        query = f"""SELECT schedule_interval, config FROM timescaledb_information.jobs
                    WHERE hypertable_name = '{table_name}'
                    AND timescaledb_information.jobs.proc_name = 'policy_retention';

                            """
        return self.execute_query(query)

    def verify_policies(self):
        raise NotImplementedError

    def create_multi_index_table_for_metadata(
        self,
        metadata,
        add_partitions: Optional[bool] = None,
    ):
        if add_partitions is None:
            partition_strategy = (
                getattr(metadata, "partition_strategy", None) or "backend_default"
            )
            if partition_strategy == "hypertable":
                add_partitions = True
            else:
                add_partitions = bool(self.execute_query(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb')"
                )[0][0])

        self._create_multi_index_base_table(metadata)

        if add_partitions is True:
            time.sleep(1)
            table_name = metadata.table_name
            create_hypertable_query = (
                "SELECT create_hypertable(" +
                "'" + (_quote_pg_identifier(getattr(metadata, "physical_schema", None) or self.default_schema) + "." + _quote_pg_identifier(table_name)).replace("'", "''") + "', " +
                "'" + str(metadata.time_index_name).replace("'", "''") + "')"
            )
            self.execute_query(create_hypertable_query)
            time.sleep(1)
            self._create_multi_index_extra_indices(metadata)

    def insert_into_multi_index_table(
        self,
        time_indexed_profile,
        chunk_stats: dict,
        records: list,
        overwrite: bool,
    ):
        time_index_name = time_indexed_profile.time_index_name
        min_d = chunk_stats["_GLOBAL_"]["min"]
        max_d = chunk_stats["_GLOBAL_"]["max"]
        table_name = time_indexed_profile.table_name
        schema_name = (
            getattr(time_indexed_profile, "schema_name", None)
            or getattr(time_indexed_profile, "physical_schema", None)
            or getattr(
                time_indexed_profile.data_source.get_concrete_instance(),
                "default_schema",
                None,
            )
        )
        connection_uri = (
            time_indexed_profile.data_source.get_concrete_instance().connection_uri
        )

        compression_details = get_compression_details(
            table_name=table_name,
            connection_uri=connection_uri,
            schema_name=schema_name,
        )
        if len(compression_details) > 0:
            compression_delta = get_compression_delta(
                table_name=table_name,
                connection_uri=connection_uri,
                schema_name=schema_name,
            )
            if datetime.datetime.now(datetime.timezone.utc) - compression_delta >= str_to_datetime(
                min_d
            ):
                decompress_table_in_range(
                    connection_uri=connection_uri,
                    start_date=str_to_datetime(min_d),
                    end_date=str_to_datetime(max_d),
                    table_name=table_name,
                    schema_name=schema_name,
                )

        super().insert_into_multi_index_table(
            time_indexed_profile=time_indexed_profile,
            chunk_stats=chunk_stats,
            records=records,
            overwrite=overwrite,
        )
