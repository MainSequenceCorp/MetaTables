"""A hosted run's logs, read from the platform with the caller's own access (ADR 0035).

The API answers a hosted log read with ``platform`` and each run's Job run. The lines
are in the platform's log store, and this process reads them with its own SDK session:
a person's, or a workload User's. The platform decides whether it may.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from threading import Lock
from time import monotonic
from uuid import uuid4

from metatables.contracts.log import MAX_ROWS, LogPage, log_row, timestamp

logger = logging.getLogger(__name__)

MAX_PLATFORM_PAGES = 20
SNAPSHOT_TTL = 600
MAX_SNAPSHOTS = 32
CURSOR_PREFIX = "platform:"

_snapshots: OrderedDict[str, dict] = OrderedDict()
_lock = Lock()


class LogCursorExpired(LookupError):
    """The page a cursor continues is gone. Read the logs again."""


def is_platform_cursor(cursor) -> bool:
    return isinstance(cursor, str) and cursor.startswith(CURSOR_PREFIX)


def _remember(snapshot: dict) -> str:
    with _lock:
        now = monotonic()
        for token in [token for token, kept in _snapshots.items() if kept["expires"] <= now]:
            del _snapshots[token]
        while len(_snapshots) >= MAX_SNAPSHOTS:
            _snapshots.popitem(last=False)
        token = str(uuid4())
        _snapshots[token] = {**snapshot, "expires": now + SNAPSHOT_TTL}
        return token


def _recall(token: str) -> dict:
    with _lock:
        snapshot = _snapshots.get(token)
        if snapshot is None or snapshot["expires"] <= monotonic():
            _snapshots.pop(token, None)
            raise LogCursorExpired("Log cursor expired. Read the logs again.")
        return snapshot


def _limit(query: dict) -> int:
    limit = query.get("limit")
    limit = 50 if limit is None else limit
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500.")
    return limit


def _availability(statuses: dict) -> str:
    values = set(statuses.values())
    if not values or values == {"available"}:
        return "available"
    return next(iter(values)) if len(values) == 1 else "partial"


def _slice(token: str, snapshot: dict, offset: int, limit: int) -> LogPage:
    end = offset + limit
    return LogPage(
        rows=snapshot["rows"][offset:end],
        next_cursor=f"{CURSOR_PREFIX}{token}:{end}" if end < len(snapshot["rows"]) else None,
        availability=_availability(snapshot["statuses"]),
        run_statuses=snapshot["statuses"],
        job_run_uids=snapshot["job_run_uids"],
        truncated=snapshot["truncated"],
        start_time=snapshot["start_time"],
        end_time=snapshot["end_time"],
    )


def _read_run(run_uid: str, job, query: dict, start, end, budget: list[int]):
    """One run's lines of its Job run; the platform filters by ``operation_uid``."""
    rows, cursor = [], None
    while budget[0] < MAX_PLATFORM_PAGES:
        page = job.get_logs(
            operation_uid=run_uid, start_time=start, end_time=end,
            level=query.get("level") or None, event=query.get("event") or None,
            cursor=cursor, limit=500, timeout=15,
        )
        budget[0] += 1
        for record in page.rows:
            value = record.model_dump(mode="json") if hasattr(record, "model_dump") else dict(record)
            # Never keep a line that lost its correlation filter.
            if str(value.get("operation_uid")) != run_uid:
                continue
            rows.append(log_row(value, uid=f"{run_uid}:{len(rows)}", run_uid=run_uid))
        cursor = page.next_cursor
        if not cursor or len(rows) >= MAX_ROWS:
            return rows, bool(cursor)
    return rows, True


def read_platform_logs(scope: str, page: LogPage, query: dict) -> LogPage:
    """Fill the API's ``platform`` answer with the lines the caller may read."""
    from mainsequence.client.exceptions import PermissionDeniedError
    from mainsequence.client.models_helpers import JobRun
    from mainsequence.client.utils import DoesNotExist

    limit = _limit(query)
    start, end = timestamp(page.start_time), timestamp(page.end_time)
    level, event = query.get("level"), query.get("event")

    def matches(row):
        return (start <= timestamp(row["timestamp"]) <= end
                and (not level or row["level"] == level) and (not event or row["event"] == event))

    jobs, rows, statuses = {}, [], dict(page.run_statuses)
    budget, truncated = [0], page.truncated
    for run_uid, job_run_uid in page.job_run_uids.items():
        found, more = [], False
        try:
            if job_run_uid not in jobs:
                try:
                    jobs[job_run_uid] = JobRun.get(uid=job_run_uid)
                except (DoesNotExist, PermissionDeniedError):
                    # The platform answers a Job run the caller may not read as one that
                    # does not exist. Asked once: its other runs get the same answer.
                    jobs[job_run_uid] = None
            if jobs[job_run_uid] is None:
                status = "access_required"
            else:
                found, more = _read_run(run_uid, jobs[job_run_uid], query, start, end, budget)
                status = "available"
        except PermissionDeniedError:
            status = "access_required"
        except Exception:
            logger.warning("Platform log read failed for Job run %s", job_run_uid, exc_info=True)
            status = "error"
        rows.extend(row for row in found if matches(row))
        statuses[run_uid] = status
        truncated = truncated or more
        if len(rows) >= MAX_ROWS:
            truncated = True
            break
    rows.sort(key=lambda row: (row["timestamp"], row["run_uid"], row["uid"]))
    snapshot = {
        "signature": (scope, level, event), "rows": rows[:MAX_ROWS], "statuses": statuses,
        "job_run_uids": dict(page.job_run_uids), "truncated": truncated,
        "start_time": page.start_time, "end_time": page.end_time,
    }
    return _slice(_remember(snapshot), snapshot, 0, limit)


def continue_platform_logs(scope: str, query: dict) -> LogPage:
    """The next page of a platform read: same filters, from this process's snapshot."""
    try:
        token, offset_text = query["cursor"][len(CURSOR_PREFIX):].split(":")
        offset = int(offset_text)
        if offset < 0:
            raise ValueError()
    except ValueError as error:
        raise ValueError("Invalid log cursor.") from error
    snapshot = _recall(token)
    if snapshot["signature"] != (scope, query.get("level"), query.get("event")):
        raise ValueError("Log cursor belongs to a different query.")
    return _slice(token, snapshot, offset, _limit(query))
