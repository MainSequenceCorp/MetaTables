"""Database DDL authority belongs to the configured environment login."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from metatables.api.backend.backends.migration_connection import migration_connection_description
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    MSSQLConnectionSettings,
    RuntimeDataSource,
    SQLiteConnectionSettings,
)


@pytest.mark.parametrize("kind", ["sqlite", "postgresql", "timescale_db", "mysql", "mssql"])
def test_connection_uses_configured_login_and_driver_options(kind):
    if kind == "sqlite":
        settings = SQLiteConnectionSettings(Path("/tmp/application-test.sqlite"))
    elif kind == "mssql":
        settings = MSSQLConnectionSettings("db.test", 1433, "app", "app_writer", "p@ss%word", "dbo")
    else:
        settings = ConnectionSettings(
            "db.test",
            3306 if kind == "mysql" else 5432,
            "app",
            "app_writer",
            "p@ss%word",
            "verify-full",
            "public",
            "utf8mb4",
            None,
            "ca-pem",
            "cert-pem",
            "key-pem",
        )
    source = RuntimeDataSource(uuid4(), kind, "AVAILABLE", "read_write", settings)
    response = migration_connection_description(source)
    url = make_url(response["uri"])
    assert response["credential_kind"] == "configured_runtime_connection"
    assert response["owner_role_name"] is None and response["expires_at"] is None
    if kind == "sqlite":
        assert url.database == str(settings.path)
    else:
        assert url.username == settings.database_user and url.password == settings.password
        if kind == "mssql":
            assert url.query["Encrypt"] == "yes" and url.query["TrustServerCertificate"] == "no"
        else:
            assert response["tls"]["client_key"] == "key-pem"
            if kind == "mysql":
                assert url.query["charset"] == "utf8mb4"
            else:
                assert url.query["sslmode"] == "verify-full"


def test_mysql_tls_modes_are_preserved():
    import ssl

    from metatables.migrations.tls import migration_tls_arguments

    for mode, required, hostname in [
        ("disable", False, False),
        ("require", False, False),
        ("verify-ca", True, False),
        ("verify-full", True, True),
    ]:
        with migration_tls_arguments({"ssl_mode": mode}, dialect="mysql") as options:
            if mode == "disable":
                assert options["ssl_disabled"] and options["ssl"] is None
            else:
                assert not options["ssl_disabled"]
                assert options["ssl"].check_hostname == hostname
                assert options["ssl"].verify_mode == (
                    ssl.CERT_REQUIRED if required else ssl.CERT_NONE
                )
