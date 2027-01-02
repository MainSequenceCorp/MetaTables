"""Client collection budgets and public transfer exceptions."""

import time
from contextlib import contextmanager

from metatables.contracts.transfer import (
    DEFAULT_LIMITS,
    PageBudget,
    TransferConflictError,
    TransferConstraintError,
    TransferDeadlineError,
    TransferError,
    TransferLimitError,
    TransferLimits,
    TransferOutcomeUnknown,
    TransferRetryExhausted,
    TransferWriteError,
    operation_deadline,
    operation_started,
    remaining_seconds,
    wire_bytes,
)


class CollectionBudget:
    def __init__(self, max_rows=None, max_bytes=None, deadline_seconds=None):
        self.max_rows = DEFAULT_LIMITS.collection_rows if max_rows is None else max_rows
        self.max_bytes = DEFAULT_LIMITS.collection_bytes if max_bytes is None else max_bytes
        seconds = DEFAULT_LIMITS.deadline_seconds if deadline_seconds is None else deadline_seconds
        if min(self.max_rows, self.max_bytes, seconds) <= 0:
            raise ValueError("Transfer budgets must be positive.")
        self.rows = self.bytes = 0
        self.started = time.monotonic()
        self.deadline = self.started + seconds

    def check(self):
        if time.monotonic() >= self.deadline:
            raise TransferDeadlineError("Collection deadline exceeded; use smaller selections.")

    @contextmanager
    def window(self):
        """Bound a page's requests by this collection's deadline, and say when it began."""
        deadline, started = operation_deadline.set(self.deadline), operation_started.set(self.started)
        try:
            yield
        finally:
            operation_started.reset(started)
            operation_deadline.reset(deadline)

    def add(self, rows):
        self.check()
        self.rows += len(rows)
        self.bytes += wire_bytes(rows)
        if self.rows > self.max_rows or self.bytes > self.max_bytes:
            raise TransferLimitError("Collection budget exceeded; use iter_batches() or a narrower selection.")
