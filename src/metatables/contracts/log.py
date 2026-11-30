"""Shared log wire records and redaction; no transport or database dependencies."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict

MAX_RECORD_BYTES = 64 * 1024
MAX_SEGMENT_BYTES = 1024 * 1024
MAX_STORE_BYTES = 256 * 1024 * 1024
MAX_STORE_FILES = 256
RETENTION_SECONDS = 7 * 24 * 3600
MAX_READ_BYTES = 16 * 1024 * 1024
MAX_ROWS = 10000
SECRET_KEY = re.compile(
    r"password|secret|token|authorization|cookie|credential|private.?key|connection.?string", re.I
)
SECRET_TEXT = re.compile(
    r"(?i)(bearer\s+)[\w.\-]+|((?:password|secret|token|api_key)\s*[=:]\s*)[^\s,;]+|([a-z][a-z0-9+.-]*://[^\s/:]+:)[^\s@]+@"
)


class LogCapture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str
    directory: str | None = None
    store_uid: str | None = None
    workspace_uid: str | None = None
    job_run_uid: str | None = None
    status: str = "pending"


def redact_text(value: str) -> str:
    return SECRET_TEXT.sub(
        lambda m: (m[1] or m[2] or m[3] or "") + "[redacted]" + ("@" if m[3] else ""), value
    )


def redact(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "[depth limit]"
    if isinstance(value, dict):
        return {
            str(k): "[redacted]" if SECRET_KEY.search(str(k)) else redact(v, depth + 1)
            for k, v in list(value.items())[:100]
        }
    if isinstance(value, (tuple, list)):
        return [redact(v, depth + 1) for v in value[:100]]
    if isinstance(value, str):
        return redact_text(value[:16000])
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), depth + 1)


def timestamp(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# What makes a line a span: the terminal event of a call, with its parent, duration
# and outcome (ADR 0033). Each is its own typed field of the row (MetaTables #174).
SPAN_TEXT_FIELDS = (
    "parent_span_id", "http_method", "route", "outcome", "dependency_type", "dependency_name",
)


def _text(value: Any) -> str | None:
    return None if value in (None, "") else redact(str(value))


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _status_code(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number == int(number) else None


def log_row(record: dict, *, uid: str, run_uid: str) -> dict:
    context = {
        key: record[key]
        for key in ("data", "operation_uid", "trace_id", "span_id", "exception", "job_run_uid")
        if key in record
    }
    return {
        "uid": uid,
        "run_uid": run_uid,
        "timestamp": timestamp(
            record.get("occurred_at") or record.get("timestamp") or record.get("time")
        ).isoformat(),
        "level": str(record.get("level") or record.get("severity") or "info").lower(),
        "event": redact(str(record.get("event") or "")),
        "message": redact(str(record.get("message") or record.get("event") or "Log entry")),
        "source": redact(
            str(record.get("component") or record.get("application_name") or "metatables")
        ),
        "context": redact(context),
        **{name: _text(record.get(name)) for name in SPAN_TEXT_FIELDS},
        "status_code": _status_code(record.get("status_code")),
        "duration_ms": _number(record.get("duration_ms")),
    }


class LogRow(BaseModel):
    uid: str
    run_uid: str
    timestamp: str
    level: str
    event: str
    message: str
    source: str
    context: dict
    # A span's own fields; null on a line that is not one.
    parent_span_id: str | None = None
    http_method: str | None = None
    route: str | None = None
    outcome: str | None = None
    dependency_type: str | None = None
    dependency_name: str | None = None
    status_code: int | None = None
    duration_ms: float | None = None


class LogPage(BaseModel):
    rows: list[LogRow]
    next_cursor: str | None
    availability: str
    run_statuses: dict[str, str]
    # Run UID to Job run UID, for each run whose status is ``platform``: its lines are
    # in the platform's log store, read by the caller with its own access (ADR 0035).
    job_run_uids: dict[str, str] = {}
    truncated: bool
    start_time: str
    end_time: str
