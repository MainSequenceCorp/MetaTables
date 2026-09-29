"""Cursor settings for server-generated table operations on caller sessions."""

from contextlib import contextmanager

from psycopg2.extras import RealDictCursor

from api.backend.backends.adapters.sqlite_connection import configure_cursor


@contextmanager
def table_cursor(connection, *, writable, timeout):
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        configure_cursor(cursor, readonly=not writable, statement_timeout_ms=timeout)
        yield cursor
