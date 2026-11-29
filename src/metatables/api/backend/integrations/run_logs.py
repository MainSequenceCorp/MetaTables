"""Shared bounded log reads; local JSONL and SDK-hosted adapters."""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException

from metatables.contracts.log import MAX_ROWS, LogCapture, log_row, timestamp
from metatables.local.run_logs import (
    _validate,
    ensure_store,
    read_local,
    segments_exist,
    store_lock,
)

logger = logging.getLogger(__name__)

MAX_RUNS = 20
SNAPSHOT_TTL = 600
MAX_SNAPSHOTS = 32


def capture_for_run(state, job_run_uid=None):
    if state.config.local_mode:
        workspace = state.binding.workspace
        if workspace is None:
            return {"mode": "unavailable", "status": "unavailable"}
        try:
            return ensure_store(workspace.database_path, str(workspace.uid)).model_dump(
                exclude_none=True
            )
        except (OSError, RuntimeError, ValueError):
            logger.warning("Local run-log store is unavailable", exc_info=True)
            return {"mode": "unavailable", "status": "unavailable"}
    return (
        {"mode": "hosted", "job_run_uid": str(job_run_uid), "status": "pending"}
        if job_run_uid
        else {"mode": "unavailable", "status": "unavailable"}
    )


def storage_key(state):
    binding = state.binding
    return (
        state.config.local_mode,
        str(binding.source_uid),
        str(binding.workspace.database_path) if binding.workspace else None,
    )


@dataclass
class LogSnapshots:
    entries: OrderedDict = field(default_factory=OrderedDict)
    lock: Lock = field(default_factory=Lock)

    def add(self, value):
        with self.lock:
            now = monotonic()
            for token in list(self.entries):
                if self.entries[token]["expires"] <= now:
                    del self.entries[token]
            while len(self.entries) >= MAX_SNAPSHOTS:
                self.entries.popitem(last=False)
            token = str(uuid4())
            self.entries[token] = {**value, "expires": now + SNAPSHOT_TTL}
            return token

    def get(self, token):
        with self.lock:
            value = self.entries.get(token)
            if value is None or value["expires"] <= monotonic():
                self.entries.pop(token, None)
                raise HTTPException(410, "Log cursor expired. Refresh the logs.")
            return value


def _query(params):
    allowed = {"cursor", "limit", "level", "event", "start_time", "end_time", "run_uid"}
    if set(params) - allowed or len(params.multi_items()) != len(params):
        raise HTTPException(422, "Unsupported or repeated log query option.")
    try:
        limit = int(params.get("limit", "50"))
        if not 1 <= limit <= 500:
            raise ValueError()
        level = params.get("level", "").lower()
        if level and level not in {"debug", "info", "warning", "error", "critical"}:
            raise ValueError()
        event = params.get("event", "")
        if len(event) > 512:
            raise ValueError()
        start, end = params.get("start_time"), params.get("end_time")
        if bool(start) != bool(end):
            raise ValueError()
        if start:
            start, end = timestamp(start), timestamp(end)
            if end <= start or end - start > timedelta(days=7):
                raise ValueError()
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "Invalid log bounds or filters.") from exc
    return {
        "limit": limit,
        "level": level,
        "event": event,
        "start_time": start,
        "end_time": end,
        "run_uid": params.get("run_uid"),
    }


def _hosted(run, capture, query, start, end, budget, jobs):
    if not capture.job_run_uid:
        return [], "unavailable", False
    from mainsequence.client.exceptions import PermissionDeniedError
    from mainsequence.client.models_helpers import JobRun
    from mainsequence.client.utils import DoesNotExist

    rows, cursor = [], None
    try:
        if capture.job_run_uid not in jobs:
            try:
                jobs[capture.job_run_uid] = JobRun.get(uid=capture.job_run_uid)
            except (DoesNotExist, PermissionDeniedError):
                # The API reads as its own workload User, and the platform answers a Job
                # run that User was not given as one that does not exist. Asked once per
                # Job run: its other attempts get the same answer.
                jobs[capture.job_run_uid] = None
                logger.warning(
                    "Hosted run-log read refused: the API cannot read Job run %s",
                    capture.job_run_uid,
                )
        job = jobs[capture.job_run_uid]
        if job is None:
            return rows, "access_required", False
        while budget[0] < MAX_RUNS:
            page = job.get_logs(
                operation_uid=str(run.uid),
                start_time=start,
                end_time=end,
                level=query["level"] or None,
                event=query["event"] or None,
                cursor=cursor,
                limit=500,
                timeout=15,
            )
            budget[0] += 1
            for record in page.rows:
                value = (
                    record.model_dump(mode="json")
                    if hasattr(record, "model_dump")
                    else dict(record)
                )
                # Never disclose a provider row that lost its correlation filter.
                if str(value.get("operation_uid")) != str(run.uid):
                    continue
                rows.append(log_row(value, uid=f"{run.uid}:{len(rows)}", run_uid=str(run.uid)))
            cursor = page.next_cursor
            if not cursor or len(rows) >= MAX_ROWS:
                return rows, "available", bool(cursor)
        return rows, "available", True
    except PermissionDeniedError:
        logger.warning(
            "Hosted run-log read refused: the API cannot read the logs of Job run %s",
            capture.job_run_uid,
        )
        return rows, "access_required", bool(rows)
    except Exception:
        logger.exception("Hosted run-log read failed")
        return rows, "error", bool(rows)


def read_logs(state, cache, runs, params, *, scope, max_runs=MAX_RUNS):
    query = _query(params)
    token = params.get("cursor")
    signature = (storage_key(state), scope, query)
    if token:
        try:
            token, offset_text = token.split(":")
            offset = int(offset_text)
            if offset < 0:
                raise ValueError()
        except ValueError as exc:
            raise HTTPException(422, "Invalid log cursor.") from exc
        snapshot = cache.get(token)
        if snapshot["signature"] != signature:
            raise HTTPException(422, "Log cursor belongs to a different query or runtime.")
        # Existing route admission checks all selected run/table access on each read.
        if not set(snapshot["run_uids"]).issubset({str(run.uid) for run in runs}):
            raise HTTPException(410, "The selected runs changed. Refresh the logs.")
        for capture in snapshot["captures"]:
            try:
                from pathlib import Path

                with store_lock(Path(capture.directory)):
                    _validate(capture)
            except (OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(410, "The local log store changed. Refresh the logs.") from exc
        if not segments_exist(snapshot["segments"]):
            raise HTTPException(410, "Log segments expired. Refresh the logs.")
    else:
        offset = 0
        end = query["end_time"] or datetime.now(timezone.utc)
        start = query["start_time"] or end - timedelta(days=7)

        def matches(row):
            return (
                start <= timestamp(row["timestamp"]) <= end
                and (not query["level"] or row["level"] == query["level"])
                and (not query["event"] or row["event"] == query["event"])
            )

        rows, statuses, segments, captures = [], {}, [], []
        budget, hosted_budget, truncated = [0], [0], len(runs) > max_runs
        jobs = {}
        for run in runs[:max_runs]:
            capture = LogCapture.model_validate(run.log_capture or {"mode": "unavailable"})
            status, found, more = "unavailable", [], False
            if state.config.local_mode and capture.mode == "local":
                # Persisted references never override the current API workspace.
                current = capture_for_run(state)
                if (
                    current.get("store_uid") == capture.store_uid
                    and current.get("directory") == capture.directory
                ):
                    try:
                        found, files, status, more = read_local(
                            capture, str(run.uid), matches, budget
                        )
                        if status == "unavailable" and capture.status == "available":
                            status = "expired"
                        segments.extend(files)
                        captures.append(capture)
                    except (OSError, RuntimeError, ValueError):
                        logger.warning("Local run-log segment read failed", exc_info=True)
                        status = "error"
                else:
                    status = "expired"
            elif not state.config.local_mode and capture.mode == "hosted":
                found, status, more = _hosted(run, capture, query, start, end, hosted_budget, jobs)
                found = [row for row in found if matches(row)]
            if capture.status == "unavailable":
                status = "unavailable"
            rows.extend(found)
            statuses[str(run.uid)] = status
            truncated = truncated or more
            if len(rows) >= MAX_ROWS:
                truncated = True
                break
        rows.sort(key=lambda row: (row["timestamp"], row["run_uid"], row["uid"]))
        rows = rows[:MAX_ROWS]
        # Bound memory as well as row count; records can carry structured context.
        import json

        total = 0
        for index, row in enumerate(rows):
            total += len(json.dumps(row))
            if total > 8 * 1024 * 1024:
                rows = rows[:index]
                truncated = True
                break
        snapshot = {
            "signature": signature,
            "run_uids": [str(run.uid) for run in runs],
            "rows": rows,
            "statuses": statuses,
            "segments": segments,
            "captures": captures,
            "truncated": truncated,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        }
        token = cache.add(snapshot)
    end_index = offset + query["limit"]
    values = set(snapshot["statuses"].values())
    availability = (
        "available"
        if not values or values == {"available"}
        else next(iter(values))
        if len(values) == 1
        else "partial"
    )
    return {
        "rows": snapshot["rows"][offset:end_index],
        "next_cursor": f"{token}:{end_index}" if end_index < len(snapshot["rows"]) else None,
        "availability": availability,
        "run_statuses": snapshot["statuses"],
        "truncated": snapshot["truncated"],
        "start_time": snapshot["start_time"],
        "end_time": snapshot["end_time"],
    }
