"""Describe the configured runtime connection for application-owned Alembic.

DDL authority belongs to the configured database login. This does not create a
role or claim that a direct database connection enforces catalog table grants.
"""

import re

from sqlalchemy.engine import URL

from metatables.api.backend.backends.registry import engine_descriptor
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError

_PLAIN_SCHEMA = re.compile(r"[a-z_][a-z0-9_]*")


def search_path_option(schema):
    """Pin unqualified application DDL to the default schema (MetaTables #50).

    The login is named `metatables`, so PostgreSQL's default `"$user", public`
    path would otherwise put unqualified tables in the catalog schema.
    """
    if not _PLAIN_SCHEMA.fullmatch(schema or "") or schema == "metatables":
        raise DataSourceAdmissionError(
            "migration_schema_invalid",
            "Application migrations need a plain default schema other than metatables.",
            status_code=409,
        )
    return f"-c search_path={schema}"


def migration_connection_description(source):
    settings = source.connection
    dialect = engine_descriptor(source.class_type).dialect
    tls = {}
    if dialect == "sqlite":
        url = URL.create("sqlite", database=str(settings.path))
    else:
        query = {}
        driver = {
            "postgresql": "postgresql+psycopg2",
            "mysql": "mysql+pymysql",
            "mssql": "mssql+pyodbc",
        }[dialect]
        if dialect == "postgresql":
            query = {
                "sslmode": settings.ssl_mode,
                "connect_timeout": "10",
                "options": search_path_option(settings.default_schema),
            }
        elif dialect == "mysql":
            query = {"charset": settings.default_charset or "utf8mb4"}
        else:
            query = {
                "driver": "ODBC Driver 18 for SQL Server",
                "Encrypt": "yes" if settings.encrypt else "no",
                "TrustServerCertificate": "yes" if settings.trust_server_certificate else "no",
            }
        if dialect in {"postgresql", "mysql"}:
            tls = {
                "ssl_mode": settings.ssl_mode,
                "ca_certificate": settings.tls_ca_certificate,
                "client_certificate": settings.tls_client_certificate,
                "client_key": settings.tls_client_key,
            }
        url = URL.create(
            driver,
            username=settings.database_user,
            password=settings.password,
            host=settings.host,
            port=settings.port,
            database=settings.database_name,
            query=query,
        )
    return {
        "ok": True,
        "data_source_uid": str(source.uid),
        "dialect": dialect,
        "credential_kind": "configured_runtime_connection",
        "role_name": None,
        "owner_role_name": None,
        "expires_at": None,
        "uri": url.render_as_string(hide_password=False),
        "tls": tls,
        "default_schema": settings.default_schema,
    }
