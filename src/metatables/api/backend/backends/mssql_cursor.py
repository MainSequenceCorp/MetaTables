"""SQL Server cursors that one thread may cancel while another closes them (#215).

Closing a pyodbc cursor frees its statement. A cancel, which runs in a thread of its own,
may still be using that statement, and the process then ends with a segmentation fault.
"""

from threading import Lock


class CancellableCursor:
    """A driver's cursor whose close waits for a running cancel, and ends later ones."""

    __slots__ = ("_cursor", "_lock", "_closed")

    def __init__(self, cursor):
        for name, value in (("_cursor", cursor), ("_lock", Lock()), ("_closed", False)):
            object.__setattr__(self, name, value)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __setattr__(self, name, value):
        # SQLAlchemy sets the driver's own options, such as fast_executemany.
        setattr(self._cursor, name, value)

    def cancel(self):
        with self._lock:
            if not self._closed:
                self._cursor.cancel()

    def close(self):
        with self._lock:
            object.__setattr__(self, "_closed", True)
            self._cursor.close()


def with_cancellable_cursors(engine):
    """Make SQLAlchemy run ``engine``'s statements on cursors that are safe to cancel."""

    class CancellableContext(engine.dialect.execution_ctx_cls):
        def create_cursor(self):
            return CancellableCursor(super().create_cursor())

    engine.dialect.execution_ctx_cls = CancellableContext
    return engine
