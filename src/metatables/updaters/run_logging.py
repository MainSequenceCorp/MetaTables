"""Scoped updater correlation and the additional local JSONL handler."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import RLock

import structlog
from mainsequence.logconf import build_application_logger, logger

from metatables.contracts.log import LogCapture
from metatables.local.run_logs import LocalLogWriter

_handlers: dict[tuple[str, str], tuple["RunFileHandler", int]] = {}
_lock = RLock()


def _data(value):
    return dict(value) if isinstance(value, dict) else {} if value is None else {"value": value}


def _correlate(_logger, _method, event):
    context = structlog.contextvars.get_contextvars()
    if context.get("operation_uid") and _data(context.get("data")).get("metatables"):
        event["operation_uid"] = context["operation_uid"]
        scoped = _data(context.get("data"))
        supplied = _data(event.get("data"))
        event["data"] = {
            **scoped,
            **supplied,
            "metatables": {**_data(supplied.get("metatables")), **_data(scoped.get("metatables"))},
        }
    return event


def configure_run_logging():
    """Initialize the existing SDK logger only if no application configured it."""
    with _lock:
        if not structlog.is_configured():
            context = structlog.contextvars.get_contextvars()
            try:
                build_application_logger()
            finally:
                structlog.contextvars.clear_contextvars()
                structlog.contextvars.bind_contextvars(**context)
        processors = structlog.get_config()["processors"]
        if _correlate not in processors:
            # After context merge, before exception formatting and rendering.
            if isinstance(processors, list):
                processors.insert(1, _correlate)
            else:
                structlog.configure(processors=[*processors[:1], _correlate, *processors[1:]])


def platform_job_reference() -> str | None:
    """Use already supplied workload metadata; never resolve a new SDK identity."""
    from uuid import UUID

    value = structlog.get_context(logger).get("job_run_uid") or os.getenv("JOB_RUN_UID")
    try:
        return str(UUID(str(value))) if value else None
    except ValueError:
        return None


class RunFileHandler(logging.Handler):
    def __init__(self, capture, run_uid):
        super().__init__()
        self.run_uid = str(run_uid)
        self.failed = False
        self.writer = LocalLogWriter(capture, self.run_uid)

    def emit(self, record):
        context = structlog.contextvars.get_contextvars()
        value = dict(record.msg) if isinstance(record.msg, dict) else {"event": record.getMessage()}
        value = {**context, **value}
        if value.get("operation_uid") != self.run_uid or self.failed:
            return
        value.setdefault(
            "timestamp", datetime.fromtimestamp(record.created, timezone.utc).isoformat()
        )
        value.setdefault("level", record.levelname.lower())
        from opentelemetry.trace import get_current_span

        span = get_current_span().get_span_context()
        if span.is_valid:
            value.setdefault("trace_id", format(span.trace_id, "032x"))
            value.setdefault("span_id", format(span.span_id, "016x"))
        # structlog processors have already formatted exceptions and tracing can
        # be supplied by the caller. Capture also accepts ordinary stdlib records.
        if record.exc_info:
            value["exception"] = logging.Formatter().formatException(record.exc_info)
        try:
            self.writer.write(value)
        except Exception:
            self.failed = True
            print("MetaTables local log capture is unavailable for this run.", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)

    def close(self):
        try:
            if hasattr(self, "writer"):
                self.writer.close("failed" if self.failed else "complete")
        except Exception:
            self.failed = True
            print("MetaTables local log capture could not be closed for this run.", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
        finally:
            super().close()


@contextmanager
def run_log_context(run, *, update_uid, output_table_uid, update_hash, execution_uid):
    configure_run_logging()
    previous = structlog.contextvars.get_contextvars()
    data = _data(previous.get("data"))
    data["metatables"] = {
        **_data(data.get("metatables")),
        "update_uid": str(update_uid),
        "output_table_uid": str(output_table_uid),
        "update_hash": update_hash,
        "execution_uid": execution_uid,
    }
    capture = LogCapture.model_validate(
        getattr(run, "log_capture", None) or {"mode": "unavailable"}
    )
    state = {"status": "unavailable" if capture.mode == "unavailable" else "available"}
    announce = previous.get("operation_uid") != str(run.uid)
    key, handler = None, None
    with structlog.contextvars.bound_contextvars(operation_uid=str(run.uid), data=data):
        try:
            if capture.mode == "local":
                key = (capture.store_uid or "", str(run.uid))
                try:
                    with _lock:
                        if key in _handlers:
                            handler, count = _handlers[key]
                            _handlers[key] = (handler, count + 1)
                        else:
                            handler = RunFileHandler(capture, run.uid)
                            logging.getLogger("mainsequence").addHandler(handler)
                            _handlers[key] = (handler, 1)
                except Exception:
                    state["status"] = "unavailable"
                    print(
                        "MetaTables local log directory is unavailable; this run cannot expose local logs.",
                        file=sys.stderr,
                    )
                    traceback.print_exc(file=sys.stderr)
            if announce:
                logger.info("metatables.update.started")
            try:
                yield state
            except BaseException:
                if announce:
                    logger.exception("metatables.update.failed")
                raise
            else:
                if announce:
                    logger.info("metatables.update.completed")
        finally:
            if handler is not None:
                with _lock:
                    _, count = _handlers[key]
                    if count == 1:
                        logging.getLogger("mainsequence").removeHandler(handler)
                        handler.close()
                        del _handlers[key]
                    else:
                        _handlers[key] = (handler, count - 1)
                if handler.failed:
                    state["status"] = "unavailable"
