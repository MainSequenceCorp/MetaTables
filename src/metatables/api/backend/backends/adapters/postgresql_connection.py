"""Open PostgreSQL DataSources using current SDK-provided connection material."""

from __future__ import annotations

import functools
import os
import sqlite3
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator

import psycopg2

from metatables.api.backend.backends.contracts import PhysicalConnectionUnavailable
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.request_timing import commit_time, database_statement, database_time

DATABASE_ERRORS = (psycopg2.Error, sqlite3.Error)

from metatables.api.backend.domain.data_source_rules import DataSourceAccess
from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource


def _tls_file(stack: ExitStack, value: str | None) -> str | None:
    if not value:
        return None
    descriptor, path = tempfile.mkstemp(prefix="metatables-tls-", suffix=".pem", text=True)
    stack.callback(Path(path).unlink, missing_ok=True)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(value)
    except BaseException:
        # ExitStack removes the file even when writing fails.
        raise
    return path


def _tls_material(settings) -> tuple[tuple[str, str | None], ...]:
    return (
        ("sslrootcert", settings.tls_ca_certificate),
        ("sslcert", settings.tls_client_certificate),
        ("sslkey", settings.tls_client_key),
    )


class _TimedCursor:
    """Counts each call into the database toward the request's database time (issue 47)."""

    @database_statement
    def execute(self, *args, **kwargs):
        return super().execute(*args, **kwargs)

    @database_statement
    def executemany(self, *args, **kwargs):
        return super().executemany(*args, **kwargs)

    @database_statement
    def copy_expert(self, *args, **kwargs):
        return super().copy_expert(*args, **kwargs)

    # A named cursor fetches from the server.
    @database_time
    def fetchone(self):
        return super().fetchone()

    @database_time
    def fetchmany(self, *args, **kwargs):
        return super().fetchmany(*args, **kwargs)

    @database_time
    def fetchall(self):
        return super().fetchall()


@functools.cache
def _timed_cursor(factory):
    return type(factory.__name__, (_TimedCursor, factory), {"__module__": __name__})


class TimedConnection(psycopg2.extensions.connection):
    """A table session's connection; its commits and every cursor it opens, of any
    factory, are timed."""

    @commit_time
    def commit(self):
        return super().commit()

    def cursor(self, name=None, cursor_factory=None, *args, **kwargs):
        factory = cursor_factory or self.cursor_factory or psycopg2.extensions.cursor
        return super().cursor(name, _timed_cursor(factory), *args, **kwargs)


class RestrictedConnection(TimedConnection):
    """A caller session's connection; configure_cursor recognizes the marker."""

    _mt_restricted = True


def _owned_connection(connect, params, settings):
    """Connect with TLS files that live exactly as long as the connection.

    libpq reads them again for each cancel request, so a reused connection keeps them.
    """
    stack = ExitStack()
    try:
        options = dict(params)
        for key, material in _tls_material(settings):
            path = _tls_file(stack, material)
            if path:
                options[key] = path
        connection = connect(**options)
    except BaseException:
        stack.close()
        raise

    def close():
        try:
            connection.close()
        finally:
            stack.close()

    return connection, close


def validate_login(settings, user, password):
    """Authenticate afresh: a pooled connection cannot detect password drift."""
    import psycopg

    params = dict(host=settings.host, port=settings.port, dbname=settings.database_name,
                  user=user, password=password, sslmode=settings.ssl_mode, connect_timeout=5)
    connection, close = _owned_connection(psycopg.connect, params, settings)
    try:
        connection.execute("SELECT 1", prepare=False)
    finally:
        close()


@contextmanager
def login_session(settings, user, password, *, prepare):
    """A psycopg connection as ``user``, reused only under the same login (ADR 0022).

    ``prepare`` opens the use's transaction with its own settings before the caller's
    statement. The session is in autocommit: psycopg sends no ``BEGIN`` of its own.
    """
    import psycopg

    from metatables.api.backend.backends.connection_pool import connection_key, server_pool

    params = dict(
        host=settings.host, port=settings.port, dbname=settings.database_name,
        user=user, password=password, sslmode=settings.ssl_mode, connect_timeout=5,
        autocommit=True,
    )
    key = connection_key("psycopg", params, _tls_material(settings))
    with server_pool(settings.host, settings.port).lease(
        key, lambda: _owned_connection(psycopg.connect, params, settings),
        reset=_reset_session, prepare=prepare,
    ) as connection:
        yield connection


@database_statement
def _reset_session(connection):
    """DISCARD ALL drops what a use left in the session: settings, role, temporary
    tables, prepared statements, cursors, listeners and advisory locks."""
    from psycopg.pq import TransactionStatus

    if connection.closed or connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("connection is not idle")
    # Caller SQL streams through unnamed statements and this runs unprepared, so
    # psycopg's prepared-statement cache stays empty and agrees with the server.
    connection.execute("DISCARD ALL", prepare=False)


def _open_table_session(params, settings):
    def connect(**options):
        connection = psycopg2.connect(**options)
        try:
            from psycopg2.extras import register_uuid
            register_uuid(conn_or_curs=connection)
        except BaseException:
            connection.close()
            raise
        return connection

    try:
        return _owned_connection(connect, params, settings)
    except Exception as exc:
        raise PhysicalConnectionUnavailable() from exc


def _ping_table_session(connection):
    try:
        # Outside a transaction, so the operation still starts its own.
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        connection.autocommit = False
    except Exception as exc:
        raise PhysicalConnectionUnavailable() from exc


def _reset_table_session(connection):
    from psycopg2 import extensions

    if connection.closed:
        raise RuntimeError("connection is closed")
    status = connection.get_transaction_status()
    if status == extensions.TRANSACTION_STATUS_ACTIVE:
        raise RuntimeError("connection is running a statement")
    if status != extensions.TRANSACTION_STATUS_IDLE:
        # Ends unread named cursors without fetching their rows (ADR 0012).
        connection.rollback()
    connection.autocommit = True
    with connection.cursor() as cursor:
        cursor.execute("DISCARD ALL")
    connection.autocommit = False


@contextmanager
def open_postgresql_connection(
    source: RuntimeDataSource,
    *,
    access: DataSourceAccess,
    operation: str,
    resolve_host: Callable[[str], str] | None = None,
    connect_timeout: int | None = None,
) -> Iterator[object]:
    """Connect after checking storage access, then close and remove TLS files.

    The caller owns transaction commit/rollback and must keep the connection
    inside this context. No password, URI, or PEM appears in raised errors.
    Operations on the DataSource's own host reuse the login's connections
    (ADR 0022): each use starts from the session defaults and pings a reused
    connection first; probes with their own host or timeout connect afresh.
    """

    if source.class_type == "sqlite":
        from metatables.api.backend.backends.adapters.sqlite_connection import (
            open_sqlite_connection,
        )
        if source.status != "AVAILABLE":
            raise PhysicalConnectionUnavailable()
        with open_sqlite_connection(source, access=access, operation=operation) as connection:
            yield connection
        return
    require_data_source_access(source, access=access)
    if source.status != "AVAILABLE":
        raise PhysicalConnectionUnavailable()
    if source.class_type not in {"postgresql", "timescale_db"}:
        raise PhysicalConnectionUnavailable()
    settings = source.connection
    host = resolve_host(settings.host) if resolve_host is not None else settings.host
    if not isinstance(host, str) or not host:
        raise PhysicalConnectionUnavailable()
    params: dict[str, object] = {
        "host": host,
        "port": settings.port,
        "dbname": settings.database_name,
        "user": settings.database_user,
        "sslmode": settings.ssl_mode,
        "connect_timeout": connect_timeout or 10,
        "connection_factory": TimedConnection,
    }
    if settings.password is not None:
        params["password"] = settings.password
    if source.execution_identity is not None:
        params.update(user=source.execution_identity.role,
                      password=source.execution_identity.password,
                      connection_factory=RestrictedConnection)
    if resolve_host is None and connect_timeout is None:
        from metatables.api.backend.backends.connection_pool import connection_key, server_pool

        key = connection_key("psycopg2", params, _tls_material(settings))
        with server_pool(settings.host, settings.port).lease(
            key, lambda: _open_table_session(params, settings),
            reset=_reset_table_session, prepare=_ping_table_session,
        ) as connection:
            yield connection
        return
    with ExitStack() as stack:
        try:
            if connect_timeout is not None:
                params["connect_timeout"] = connect_timeout
                params["options"] = f"-c statement_timeout={connect_timeout * 1000}"
            for key, material in _tls_material(settings):
                path = _tls_file(stack, material)
                if path:
                    params[key] = path
            connection = psycopg2.connect(**params)
            from psycopg2.extras import register_uuid
            register_uuid(conn_or_curs=connection)
        except Exception as exc:
            raise PhysicalConnectionUnavailable() from exc
        stack.callback(connection.close)
        yield connection
