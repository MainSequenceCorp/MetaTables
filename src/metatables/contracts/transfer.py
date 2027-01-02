"""Versioned JSON transfer budgets, shared by the API and Python client."""

import json
import logging
import time
from contextvars import ContextVar
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


class TransferLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    version: int = 1
    max_page_rows: int = Field(default=10_000, ge=1, le=10_000)
    max_chunk_rows: int = Field(default=10_000, ge=1, le=10_000)
    max_request_bytes: int = Field(default=12_100_000, ge=1024)
    max_encoded_bytes: int = 12_000_000
    max_compressed_bytes: int = 8_000_000
    max_decoded_bytes: int = 24_000_000
    max_response_bytes: int = 8 * 1024 * 1024
    max_row_bytes: int = 1024 * 1024
    envelope_reserve_bytes: int = 64 * 1024
    collection_rows: int = 100_000
    collection_bytes: int = 64 * 1024 * 1024
    deadline_seconds: int = 60
    # The API admits T data requests per process (`serving.concurrency`, ADR 0022) and
    # publishes its effective T; a request waits for a slot within its deadline.
    concurrent_requests: int = 20
    queue_seconds: int = 60
    chunk_receipts: bool = True
    receipt_retention: str = "indefinite"


DEFAULT_LIMITS = TransferLimits()
operation_deadline: ContextVar[float | None] = ContextVar("transfer_deadline", default=None)
# When the collection that set operation_deadline began, so a failure reports the whole read.
operation_started: ContextVar[float | None] = ContextVar("transfer_started", default=None)
operation_cancellation: ContextVar[object | None] = ContextVar("transfer_cancellation", default=None)


class OperationCancellation:
    def __init__(self):
        self.lock, self.callbacks, self.cancelled = Lock(), {}, False

    def register(self, callback):
        """Call ``callback`` on a disconnect, until the returned function is called.

        That function waits for a callback that is running: once it returns, the callback
        uses nothing any more, and the caller may close what it cancels (#215).
        """
        key, running = object(), Lock()

        def run():
            with running:
                with self.lock:
                    registered = key in self.callbacks
                if registered:
                    callback()

        with self.lock:
            self.callbacks[key] = run
            cancelled = self.cancelled
        if cancelled:
            run()

        def unregister():
            with self.lock:
                self.callbacks.pop(key, None)
            with running:
                pass
        return unregister

    def cancel(self):
        with self.lock:
            self.cancelled = True
            callbacks = list(self.callbacks.values())
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.warning("Disconnect callback failed", exc_info=True)
                pass  # The request's database operation reports its own outcome.


def on_disconnect(callback):
    scope = operation_cancellation.get()
    return scope.register(callback) if scope else lambda: None


class TransferError(RuntimeError):
    """A bounded transfer could not finish; no partial DataFrame is returned."""


class TransferLimitError(TransferError):
    pass


class TransferDeadlineError(TransferError):
    pass


class TransferRetryExhausted(TransferError):
    pass


class TransferConflictError(TransferError):
    pass


class TransferConstraintError(TransferConflictError):
    """A constraint of the table refused a row of the chunk, and nothing of it was written.

    ``kind`` is foreign_key, unique, not_null, check or exclusion. ``constraint``,
    ``columns`` and ``value`` are what the database told: the value is the caller's own.
    """

    def __init__(self, message, *, kind, constraint=None, columns=(), value=None):
        super().__init__(message)
        self.kind, self.constraint = kind, constraint
        self.columns, self.value = tuple(columns), value


class TransferWriteError(TransferConflictError):
    """The database failed while writing the chunk, and nothing of it was written.

    ``step`` is where (prepare, lock, replace, insert or statistics) and ``cause`` why,
    with the database's own ``database_code`` when it gave one. ``transient`` says whether
    the cause can pass on its own, or is None when it is unknown; whether the chunk may be
    sent again is the receipt's ``retry_allowed``. ``trace_id`` finds the API's log.
    """

    def __init__(self, message, *, step, cause, transient=None, database_code=None, trace_id=None):
        super().__init__(message)
        self.step, self.cause, self.transient = step, cause, transient
        self.database_code, self.trace_id = database_code, trace_id


class TransferOutcomeUnknown(TransferError):
    def __init__(self, message, *, operation_id=None, chunk_key=None, completed_chunks=0):
        super().__init__(message)
        self.operation_id = operation_id
        self.chunk_key = chunk_key
        self.completed_chunks = completed_chunks


def remaining_seconds(default=60):
    cancellation = operation_cancellation.get()
    if cancellation is not None and cancellation.cancelled:
        raise TransferDeadlineError("transfer_disconnected")
    deadline = operation_deadline.get()
    remaining = default if deadline is None else min(default, deadline - time.monotonic())
    if remaining <= 0:
        raise TransferDeadlineError("transfer_deadline_exceeded")
    return remaining


def wire_bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False).encode("utf-8"))


class PageBudget:
    """Count JSON rows before retaining them; reserve space for the envelope."""

    def __init__(self, limits=DEFAULT_LIMITS):
        self.limits = limits
        self.bytes = limits.envelope_reserve_bytes
        self.count = 0

    def add(self, row):
        remaining_seconds()
        size = wire_bytes(row) + 1
        if size > self.limits.max_row_bytes:
            raise TransferLimitError("transfer_row_too_large")
        if self.bytes + size > self.limits.max_response_bytes:
            if not self.count:
                raise TransferLimitError("transfer_row_too_large")
            return False
        self.bytes += size
        self.count += 1
        return True

