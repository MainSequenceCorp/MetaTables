"""Open PostgreSQL DataSources using current SDK-provided connection material."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator

import psycopg2

from metatables.api.backend.backends.contracts import PhysicalConnectionUnavailable
from metatables.api.backend.domain.data_source_rules import require_data_source_access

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
    with ExitStack() as stack:
        try:
            params: dict[str, object] = {
                "host": host,
                "port": settings.port,
                "dbname": settings.database_name,
                "user": settings.database_user,
                "sslmode": settings.ssl_mode,
                "connect_timeout": connect_timeout or 10,
            }
            if settings.password is not None:
                params["password"] = settings.password
            if source.execution_identity is not None:
                class RestrictedConnection(psycopg2.extensions.connection):
                    _mt_restricted = True
                params.update(user=source.execution_identity.role,
                              password=source.execution_identity.password,
                              connection_factory=RestrictedConnection)
            if connect_timeout is not None:
                params["connect_timeout"] = connect_timeout
                params["options"] = f"-c statement_timeout={connect_timeout * 1000}"
            for key, material in (
                ("sslrootcert", settings.tls_ca_certificate),
                ("sslcert", settings.tls_client_certificate),
                ("sslkey", settings.tls_client_key),
            ):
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
