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
                # The login's "$user" schema is the catalog: pin the default (#50).
                assert url.query["options"] == "-c search_path=public"


@pytest.mark.parametrize("schema", ["metatables", "Public", "app data", "", None])
def test_migration_search_path_refuses_catalog_and_unsafe_schemas(schema):
    from metatables.api.backend.backends.migration_connection import search_path_option
    from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError

    with pytest.raises(DataSourceAdmissionError):
        search_path_option(schema)


def test_preflight_refuses_misplaced_and_unreachable_provider_tables():
    from types import SimpleNamespace

    from metatables.api.app.routes.migration_connection import provider_storage_problem

    tables = [
        SimpleNamespace(physical_schema="public", physical_table_name="app__version"),
        SimpleNamespace(physical_schema=None, physical_table_name="app__item"),
    ]

    def row(schema, name, owner="mt_owner", reachable=True):
        return dict(schema_name=schema, table_name=name, owner=owner, owner_reachable=reachable)

    assert provider_storage_problem(tables, [row("public", "app__item")]) is None
    # Catalog tables are never provider tables, and other schemas are only hints.
    assert provider_storage_problem(
        tables, [row("metatables", "namespace"), row("archive", "app__item", reachable=False)]
    ) is None
    misplaced = provider_storage_problem(
        tables, [row("public", "app__version"), row("metatables", "app__item")]
    )
    assert misplaced["code"] == "provider_tables_misplaced"
    assert misplaced["tables"] == ["metatables.app__item"]
    unreachable = provider_storage_problem(
        tables, [row("public", "app__item", owner="ms_ds_x_migration_owner", reachable=False)]
    )
    assert unreachable["code"] == "provider_tables_owner_unreachable"
    assert unreachable["owners"] == ["ms_ds_x_migration_owner"]


def test_postgresql_version_table_never_relies_on_search_path():
    from types import SimpleNamespace

    from metatables.migrations.connection import version_schema

    def config(declared, default="public"):
        return SimpleNamespace(attributes={
            "mainsequence_migration_provider": SimpleNamespace(version_table_schema=declared),
            "metatables_default_schema": default,
        })

    assert version_schema(config(None), "postgresql") == "public"
    assert version_schema(config(None, default=None), "postgresql") == "public"
    assert version_schema(config("public"), "postgresql") == "public"
    assert version_schema(config("ledger"), "postgresql") == "ledger"
    assert version_schema(config(None), "sqlite") is None


@pytest.mark.parametrize(
    "path, declared, refused",
    [
        (["public"], None, False),
        (["metatables", "public"], None, True),
        (["public", "metatables"], None, True),
        (["public"], "metatables", True),
    ],
)
def test_client_refuses_sessions_that_could_reach_the_catalog(path, declared, refused):
    from types import SimpleNamespace

    from metatables.migrations.connection import require_default_schema_session

    class Connection:
        dialect = SimpleNamespace(name="postgresql")
        rolled_back = False

        def in_transaction(self):
            return False

        def exec_driver_sql(self, statement):
            assert "current_schemas(false)" in statement
            return [(schema,) for schema in path]

        def rollback(self):
            self.rolled_back = True

    table = SimpleNamespace(schema=declared)
    migration = SimpleNamespace(
        target_metadata=SimpleNamespace(tables={"item": table}), version_table_schema=None
    )
    config = SimpleNamespace(attributes={"metatables_default_schema": "public"})
    connection = Connection()
    if refused:
        with pytest.raises(RuntimeError):
            require_default_schema_session(connection, migration, config)
    else:
        require_default_schema_session(connection, migration, config)
        assert connection.rolled_back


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
