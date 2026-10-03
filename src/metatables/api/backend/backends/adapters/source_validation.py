"""Bounded, read-only connection probes for registered database engines."""

import ssl
from contextlib import ExitStack, closing
from dataclasses import replace

from metatables.api.backend.backends.adapters.postgresql_connection import (
    _tls_file,
    open_postgresql_connection,
)
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


def _odbc_value(value):
    # ODBC braces keep semicolons and closing braces inside a single value.
    return "{" + str(value).replace("}", "}}") + "}"


def validate_connection(source):
    require_data_source_access(source, access='read')
    settings = source.connection
    with ExitStack() as stack:
        if source.class_type in {"postgresql", "timescale_db", "sqlite"}:
            connection = stack.enter_context(open_postgresql_connection(
                replace(source, status="AVAILABLE"), access="read", operation="validate",
                connect_timeout=10,
            ))
        elif source.class_type == "mysql":
            try:
                import pymysql
            except ImportError as exc:
                raise DataSourceIntegrationError("mysql_driver_unavailable") from exc
            tls = None
            if settings.ssl_mode != "disable":
                tls = ssl.create_default_context(cadata=settings.tls_ca_certificate)
                tls.check_hostname = settings.ssl_mode == "verify-full"
                tls.verify_mode = (ssl.CERT_REQUIRED if settings.ssl_mode in {"verify-ca", "verify-full"}
                                   else ssl.CERT_NONE)
                if settings.tls_client_certificate:
                    tls.load_cert_chain(
                        _tls_file(stack, settings.tls_client_certificate),
                        _tls_file(stack, settings.tls_client_key),
                    )
            connection = stack.enter_context(closing(pymysql.connect(
                host=settings.host, port=settings.port, database=settings.database_name,
                user=settings.database_user, password=settings.password or "",
                charset=settings.default_charset, connect_timeout=10,
                read_timeout=10, write_timeout=10, autocommit=False,
                ssl=tls, ssl_disabled=tls is None,
            )))
            if tls is not None:
                with closing(connection.cursor()) as cursor:
                    cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                    result = cursor.fetchone()
                    if not result or not result[1]:
                        raise DataSourceIntegrationError("mysql_tls_required")
        elif source.class_type == "mssql":
            try:
                import pyodbc
            except (ImportError, OSError) as exc:
                raise DataSourceIntegrationError("mssql_driver_unavailable") from exc
            values = {
                "DRIVER": "ODBC Driver 18 for SQL Server",
                "SERVER": f"tcp:{settings.host},{settings.port}",
                "DATABASE": settings.database_name, "UID": settings.database_user,
                "PWD": settings.password or "", "Encrypt": "yes" if settings.encrypt else "no",
                "TrustServerCertificate": "yes" if settings.trust_server_certificate else "no",
            }
            connection_string = ";".join(f"{key}={_odbc_value(value)}" for key, value in values.items())
            connection = stack.enter_context(closing(pyodbc.connect(
                connection_string, timeout=10, autocommit=False,
            )))
            connection.timeout = 10
        else:
            raise DataSourceIntegrationError("unsupported_data_source_engine")
        with closing(connection.cursor()) as cursor:
            cursor.execute("SELECT 1")
            if cursor.fetchone()[0] != 1:
                raise DataSourceIntegrationError("unexpected_validation_result")
