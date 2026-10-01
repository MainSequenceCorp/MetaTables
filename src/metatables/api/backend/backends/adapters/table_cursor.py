"""Cursor settings for server-generated table operations on caller sessions."""

from contextlib import contextmanager

from psycopg2.extras import RealDictCursor

from metatables.api.backend.backends.adapters.sqlite_connection import configure_cursor


@contextmanager
def table_cursor(connection, *, writable, timeout):
    from metatables.transfer_contract import remaining_seconds
    timeout = min(timeout, max(1, int(remaining_seconds() * 1000)))
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        configure_cursor(cursor, readonly=not writable, statement_timeout_ms=timeout)
        from metatables.transfer_contract import on_disconnect

        from .sqlite_connection import SQLiteConnection
        cancel = connection.raw.interrupt if isinstance(connection, SQLiteConnection) else connection.cancel
        unregister = on_disconnect(cancel)
        try:
            yield cursor
        finally:
            unregister()


@contextmanager
def read_cursor(connection, *, timeout=30000):
    """Named PostgreSQL cursor; SQLite already fetches incrementally."""
    from uuid import uuid4

    from .sqlite_connection import SQLiteConnection

    with table_cursor(connection, writable=False, timeout=timeout) as setup:
        if isinstance(connection, SQLiteConnection):
            yield setup
        else:
            with connection.cursor(name="mt_read_" + uuid4().hex, cursor_factory=RealDictCursor) as cursor:
                cursor.itersize = 1
                yield cursor
