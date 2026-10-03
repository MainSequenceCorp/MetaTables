"""Local backend port of Connections timescaledb operations.

These helpers are internal. HTTP callers must authorize catalog scope and resolve
the selected DataSource and its storage access mode before calling them.
"""

import logging
from contextlib import closing
from typing import Any, Optional

import psycopg2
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

logger = logging.getLogger(__name__)

_normalize_timescaledb_status_value = _normalize_database_status_value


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
        logger.warning("TimescaleDB snapshot failed", exc_info=True)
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
