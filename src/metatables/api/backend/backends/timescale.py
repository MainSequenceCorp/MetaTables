"""TimescaleDB hypertables, compression/retention policies and job status (ADR 0015).

Policies live in TimescaleDB as background jobs; MetaTables keeps no copy. Every
statement runs as the API's DataSource login, which owns the hypertables because
Timescale starts each policy job as the hypertable owner and requires LOGIN.
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import quote_ident

from metatables.api.backend.backends.adapters.postgresql_connection import (
    open_postgresql_connection,
)

logger = logging.getLogger(__name__)

MINIMUM_VERSION = (2, 11)
POLICY_KINDS = ("compression", "retention")
_PROCS = {"policy_compression": "compression", "policy_retention": "retention"}
_AFTER = {"compression": "compress_after", "retention": "drop_after"}
_JOBS = """
SELECT to_jsonb(j) AS job, to_jsonb(s) AS stats
FROM timescaledb_information.jobs j
LEFT JOIN timescaledb_information.job_stats s ON s.job_id = j.job_id
{where}
ORDER BY j.job_id
"""


class TimescaleError(RuntimeError):
    """A safe machine code; the physical change did not happen."""

    def __init__(self, code: str, *, status_code: int = 409):
        super().__init__(code)
        self.code, self.status_code = code, status_code


@dataclass(frozen=True)
class Policy:
    after: str | None = None
    schedule_interval: str | None = None
    initial_start: datetime.datetime | None = None
    timezone: str | None = None


def version_supported(version: str | None) -> bool:
    match = re.match(r"(\d+)\.(\d+)", version or "")
    return match is not None and (int(match[1]), int(match[2])) >= MINIMUM_VERSION


def eligibility(version: str | None, *, hypertable: bool) -> dict:
    if version is None:
        reason = "timescale_extension_missing"
    elif not version_supported(version):
        reason = "timescale_version_unsupported"
    elif not hypertable:
        reason = "timescale_not_hypertable"
    else:
        reason = None
    return {"eligible": reason is None, "reason": reason, "timescale_version": version}


def compression_settings(time_index_name: str, identity_dimensions: Sequence[str]) -> dict:
    """Segment by the identity dimensions and order by time, from the storage layout."""
    return {"segmentby": list(identity_dimensions), "orderby": f"{time_index_name} DESC"}


def _moment(value: Any) -> Any:
    # job_stats reports never-run times as +/-infinity.
    return None if value in ("infinity", "-infinity") else value


def job_payload(job: Mapping, stats: Mapping | None, last_error: str | None = None) -> dict:
    stats = stats or {}
    scheduled = bool(job.get("scheduled"))
    if not scheduled:
        status = "Paused"
    elif stats.get("job_status") == "Running":
        status = "Running"
    elif stats.get("last_run_status") == "Failed":
        status = "Failed"
    else:
        status = "Scheduled"
    return {
        "job_id": job["job_id"],
        "kind": _PROCS.get(job.get("proc_name"), "other"),
        "proc_name": job.get("proc_name"),
        "table_uid": None,
        "table_identifier": None,
        "hypertable_schema": job.get("hypertable_schema"),
        "hypertable_name": job.get("hypertable_name"),
        "scheduled": scheduled,
        "status": status,
        "schedule_interval": job.get("schedule_interval"),
        "last_run_status": stats.get("last_run_status"),
        "last_run_started_at": _moment(stats.get("last_run_started_at")),
        "last_successful_finish": _moment(stats.get("last_successful_finish")),
        "next_start": _moment(stats.get("next_start") or job.get("next_start")),
        "total_runs": stats.get("total_runs"),
        "total_failures": stats.get("total_failures"),
        "last_error": last_error,
    }


def policy_state(job: Mapping | None, kind: str) -> dict:
    if job is None:
        return {"after": None, "schedule_interval": None, "initial_start": None,
                "timezone": None, "job_id": None}
    config = job.get("config") or {}
    return {
        "after": config.get(_AFTER[kind]),
        "schedule_interval": job.get("schedule_interval"),
        "initial_start": _moment(job.get("initial_start")),
        "timezone": job.get("timezone"),
        "job_id": job["job_id"],
    }


def _version(cursor) -> str | None:
    cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    row = cursor.fetchone()
    return row[0] if row else None


def _compression_enabled(cursor, schema: str, table: str) -> bool | None:
    """Return None when the table is not a hypertable."""
    cursor.execute(
        "SELECT compression_enabled FROM timescaledb_information.hypertables "
        "WHERE hypertable_schema = %s AND hypertable_name = %s",
        [schema, table],
    )
    row = cursor.fetchone()
    return None if row is None else bool(row[0])


def _own(cursor, schema: str, table: str) -> None:
    cursor.execute(
        "SELECT pg_get_userbyid(relowner) = current_user FROM pg_class WHERE oid = %s::regclass",
        [sql.Identifier(schema, table).as_string(cursor)],
    )
    if not cursor.fetchone()[0]:
        cursor.execute(
            sql.SQL("ALTER TABLE {} OWNER TO CURRENT_USER").format(sql.Identifier(schema, table))
        )


def _jobs(cursor, schema: str | None = None, table: str | None = None) -> list[tuple[dict, dict]]:
    """Read jobs with an autocommit cursor; job errors are optional."""
    where, params = sql.SQL(""), []
    if table is not None:
        where = sql.SQL("WHERE j.hypertable_schema = %s AND j.hypertable_name = %s")
        params = [schema, table]
    cursor.execute(sql.SQL(_JOBS).format(where=where), params)
    rows = [(job, stats) for job, stats in cursor.fetchall()]
    errors: dict[int, str] = {}
    if rows:
        try:
            cursor.execute(
                "SELECT DISTINCT ON (job_id) job_id, err_message "
                "FROM timescaledb_information.job_errors WHERE job_id = ANY(%s) "
                "ORDER BY job_id, finish_time DESC",
                [[job["job_id"] for job, _ in rows]],
            )
            errors = dict(cursor.fetchall())
        except psycopg2.Error:
            logger.warning("TimescaleDB job errors are unavailable", exc_info=True)
            errors = {}
    return [(job, job_payload(job, stats, errors.get(job["job_id"]))) for job, stats in rows]


def _compression_stats(cursor, schema: str, table: str) -> dict | None:
    try:
        cursor.execute(
            "SELECT to_jsonb(s) FROM hypertable_compression_stats(%s::regclass) s",
            [sql.Identifier(schema, table).as_string(cursor)],
        )
        rows = [row[0] for row in cursor.fetchall()]
    except psycopg2.Error:
        logger.warning("TimescaleDB compression statistics are unavailable", exc_info=True)
        return None
    if not rows:
        return None

    def total(key):
        values = [row.get(key) for row in rows if row.get(key) is not None]
        return sum(values) if values else None

    return {
        "total_chunks": total("total_chunks"),
        "compressed_chunks": total("number_compressed_chunks"),
        "before_bytes": total("before_compression_total_bytes"),
        "after_bytes": total("after_compression_total_bytes"),
    }


def read_table_policies(
    source, *, schema: str, table: str, time_index_name: str, identity_dimensions: Sequence[str],
) -> dict:
    with open_postgresql_connection(source, access="read", operation="timescale_policies") as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            version = _version(cursor)
            enabled = _compression_enabled(cursor, schema, table) if version else None
            result = {
                "eligibility": eligibility(version, hypertable=enabled is not None),
                "compression": policy_state(None, "compression"),
                "retention": policy_state(None, "retention"),
                "compression_settings": compression_settings(time_index_name, identity_dimensions),
                "compression_stats": None,
                "jobs": [],
            }
            if not result["eligibility"]["eligible"]:
                return result
            jobs = _jobs(cursor, schema, table)
            for kind in POLICY_KINDS:
                raw = next((job for job, payload in jobs if payload["kind"] == kind), None)
                result[kind] = policy_state(raw, kind)
            result["jobs"] = [payload for _, payload in jobs]
            if enabled:
                result["compression_stats"] = _compression_stats(cursor, schema, table)
            return result


def _validate(cursor, compression: Policy, retention: Policy) -> None:
    for policy in (compression, retention):
        for value in (policy.after, policy.schedule_interval):
            if value is None:
                continue
            try:
                cursor.execute("SELECT %s::interval > interval '0'", [value])
                positive = cursor.fetchone()[0]
            except psycopg2.Error:
                positive = False
            if not positive:
                raise TimescaleError("timescale_invalid_interval", status_code=422)
        if policy.timezone is not None:
            try:
                cursor.execute("SELECT now() AT TIME ZONE %s", [policy.timezone])
            except psycopg2.Error as exc:
                raise TimescaleError("timescale_invalid_timezone", status_code=422) from exc
    if compression.after is not None and retention.after is not None:
        cursor.execute("SELECT %s::interval > %s::interval", [retention.after, compression.after])
        if not cursor.fetchone()[0]:
            raise TimescaleError("timescale_retention_not_after_compression", status_code=422)


def _enable_compression(connection, schema, table, time_index_name, identity_dimensions):
    options = [sql.SQL("timescaledb.compress")]
    if identity_dimensions:
        segmentby = ", ".join(quote_ident(name, connection) for name in identity_dimensions)
        options.append(sql.SQL("timescaledb.compress_segmentby = {}").format(sql.Literal(segmentby)))
    orderby = f"{quote_ident(time_index_name, connection)} DESC"
    options.append(sql.SQL("timescaledb.compress_orderby = {}").format(sql.Literal(orderby)))
    return sql.SQL("ALTER TABLE {} SET ({})").format(
        sql.Identifier(schema, table), sql.SQL(", ").join(options)
    )


def _add_policy(cursor, kind: str, relation: str, policy: Policy) -> None:
    arguments = [f"{_AFTER[kind]} => %s::interval"]
    params: list[Any] = [relation, policy.after]
    for name, cast, value in (
        ("schedule_interval", "interval", policy.schedule_interval),
        ("initial_start", "timestamptz", policy.initial_start),
        ("timezone", "text", policy.timezone),
    ):
        if value is not None:
            arguments.append(f"{name} => %s::{cast}")
            params.append(value)
    cursor.execute(f"SELECT add_{kind}_policy(%s::regclass, {', '.join(arguments)})", params)


def apply_table_policies(
    source, *, schema: str, table: str, time_index_name: str,
    identity_dimensions: Sequence[str], compression: Policy, retention: Policy,
) -> None:
    """Replace both policies in one transaction; removing compression keeps compressed chunks."""
    with open_postgresql_connection(source, access="write", operation="timescale_policies") as connection:
        try:
            with connection.cursor() as cursor:
                version = _version(cursor)
                if version is None:
                    raise TimescaleError("timescale_extension_missing")
                if not version_supported(version):
                    raise TimescaleError("timescale_version_unsupported")
                enabled = _compression_enabled(cursor, schema, table)
                if enabled is None:
                    raise TimescaleError("timescale_not_hypertable")
                _validate(cursor, compression, retention)
                _own(cursor, schema, table)
                if compression.after is not None and not enabled:
                    cursor.execute(_enable_compression(
                        connection, schema, table, time_index_name, identity_dimensions
                    ))
                relation = sql.Identifier(schema, table).as_string(connection)
                for kind, policy in (("compression", compression), ("retention", retention)):
                    cursor.execute(
                        f"SELECT remove_{kind}_policy(%s::regclass, if_exists => TRUE)", [relation]
                    )
                    if policy.after is not None:
                        _add_policy(cursor, kind, relation, policy)
            connection.commit()
        except TimescaleError:
            connection.rollback()
            raise
        except psycopg2.Error as exc:
            connection.rollback()
            invalid = (getattr(exc, "pgcode", None) or "").startswith("22")
            raise TimescaleError(
                "timescale_invalid_policy" if invalid else "timescale_policy_failed",
                status_code=422 if invalid else 409,
            ) from exc


def ensure_hypertable(source, *, schema: str, table: str, time_index_name: str) -> None:
    """Convert a time-index table on its time index, keeping the migration's indexes."""
    with open_postgresql_connection(source, access="write", operation="timescale_hypertable") as connection:
        try:
            with connection.cursor() as cursor:
                if _version(cursor) is None:
                    raise TimescaleError("timescale_extension_missing")
                # Re-own the ordinary table before conversion. Reassigning a
                # populated hypertable afterwards also reassigns its chunks,
                # requiring CREATE on Timescale's internal schema. The API login
                # already owns the application schema and must own policy jobs.
                # Both steps stay in this transaction, so conversion failures
                # restore the former owner as well as the ordinary table.
                _own(cursor, schema, table)
                if _compression_enabled(cursor, schema, table) is None:
                    cursor.execute(
                        "SELECT create_hypertable(%s::regclass, %s::name, "
                        "create_default_indexes => FALSE, if_not_exists => TRUE, migrate_data => TRUE)",
                        [sql.Identifier(schema, table).as_string(connection), time_index_name],
                    )
            connection.commit()
        except TimescaleError:
            connection.rollback()
            raise
        except psycopg2.Error as exc:
            connection.rollback()
            raise TimescaleError("timescale_hypertable_failed") from exc


def read_jobs(source) -> dict:
    with open_postgresql_connection(source, access="read", operation="timescale_jobs") as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            version = _version(cursor)
            jobs = [payload for _, payload in _jobs(cursor)] if version else []
            return {"timescale_version": version, "jobs": jobs}


def is_hypertable(connection, schema: str, table: str) -> bool:
    """Check through a SQLAlchemy connection; False when the extension is absent."""
    from sqlalchemy import text

    if connection.execute(
        text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
    ).first() is None:
        return False
    return connection.execute(
        text("SELECT 1 FROM timescaledb_information.hypertables "
             "WHERE hypertable_schema = :schema AND hypertable_name = :table"),
        {"schema": schema, "table": table},
    ).first() is not None


def convert_time_index_table(source, table, specialization, *, convert=ensure_hypertable) -> None:
    """Make a time-index table a hypertable on TimescaleDB unless its layout opts out."""
    if getattr(source, "class_type", None) != "timescale_db" or specialization is None:
        return
    layout = specialization.storage_layout or {}
    if (layout.get("partitioning") or {}).get("strategy") == "none":
        return
    convert(
        source=source,
        schema=table.physical_schema or source.connection.default_schema,
        table=table.physical_table_name,
        time_index_name=specialization.time_index_name,
    )
