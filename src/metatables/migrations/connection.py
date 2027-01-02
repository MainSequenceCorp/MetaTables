"""Client Alembic engines, using the selected runtime's connection and TLS."""

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from metatables.compiled_sql.sqlite import DRIVER, SQLiteNamespaces

from . import sqlite as _sqlite  # Registers SQLite DDL and batch rules.
from .tls import migration_tls_arguments

CATALOG_SCHEMA = "metatables"


def version_schema(config, dialect):
    schema = config.attributes["mainsequence_migration_provider"].version_table_schema
    if dialect in {"sqlite", "mysql"} and schema in (None, "public"):
        return None
    if dialect == "mssql" and schema in (None, "public"):
        return config.attributes.get("metatables_default_schema", "dbo")
    if dialect == "postgresql" and schema is None:
        # Never left to search_path: the registry is the table the catalog
        # registers, in the default schema (MetaTables #50).
        return config.attributes.get("metatables_default_schema") or "public"
    return schema


def require_default_schema_session(connection, migration, config):
    """Refuse a PostgreSQL session whose unqualified names could leave the default schema.

    MetaTables issues migration connections pinned to the default schema; the
    `metatables` login's own `"$user"` schema is the catalog (MetaTables #50).
    """
    if connection.dialect.name != "postgresql":
        return
    declared = {table.schema for table in migration.target_metadata.tables.values()}
    if CATALOG_SCHEMA in declared | {migration.version_table_schema}:
        raise RuntimeError(
            f"Application tables cannot use the reserved {CATALOG_SCHEMA} schema."
        )
    expected = config.attributes.get("metatables_default_schema") or "public"
    began = not connection.in_transaction()
    path = [row[0] for row in connection.exec_driver_sql(
        "SELECT unnest(current_schemas(false))::text"
    )]
    if began:
        connection.rollback()
    if path != [expected]:
        raise RuntimeError(
            f"The migration connection resolves unqualified names in {path or 'no schema'}; "
            f"MetaTables requires exactly [{expected!r}]. Use the connection MetaTables "
            "issues for this provider or set search_path to the default schema."
        )


def provider_schemas(migration):
    """The schemas a provider names: those of its tables, its version table and its keys' targets."""
    schemas = {migration.version_table_schema}
    for table in migration.target_metadata.tables.values():
        schemas.add(table.schema)
        for key in table.foreign_keys:
            schema, _dot, _table = key.target_fullname.rpartition(".")[0].rpartition(".")
            schemas.add(schema or None)
    return schemas


def require_namespaces(connection, migration):
    """A caller's own SQLite connection has to name ``ledger.account`` as MetaTables does."""
    if connection.dialect.name != "sqlite":
        return
    if not isinstance(connection.dialect, SQLiteNamespaces):
        raise RuntimeError(
            "This SQLite connection does not know namespaces, so the provider's tables would get "
            f"the wrong names. Create its engine with create_engine('{DRIVER}:///...'), or pass "
            "MetaTables a URL instead of a connection."
        )
    connection.dialect.namespaces |= {schema for schema in provider_schemas(migration) if schema}


@contextmanager
def migration_engine(config):
    url = make_url(config.get_main_option("sqlalchemy.url"))
    dialect = url.get_backend_name()
    migration = config.attributes["mainsequence_migration_provider"]
    if dialect not in migration.supported_dialects:
        raise ValueError(f"The application provider does not support {dialect}.")
    config.attributes["metatables_version_table_schema"] = version_schema(config, dialect)
    with migration_tls_arguments(
        config.attributes.get("metatables_migration_tls"), dialect=dialect
    ) as args:
        if dialect == "mssql":
            args["timeout"] = 10
        options = {}
        if dialect == "sqlite":
            # One file, in which ``ledger.account`` is ``ledger__account`` (ADR 0042).
            url = url.set(drivername=DRIVER)
            options["namespaces"] = tuple(provider_schemas(migration))
        engine = create_engine(
            url, poolclass=NullPool, connect_args=args, hide_parameters=True, **options)
        try:
            if dialect == "sqlite":
                @event.listens_for(engine, "connect")
                def sqlite_connect(connection, _record):
                    connection.isolation_level = None
                    # Batch rebuilds drop and recreate referenced tables; the
                    # environment runs PRAGMA foreign_key_check before commit.
                    connection.execute("PRAGMA foreign_keys = OFF")
                    connection.execute("PRAGMA busy_timeout = 30000")

                @event.listens_for(engine, "begin")
                def sqlite_begin(connection):
                    connection.exec_driver_sql("BEGIN IMMEDIATE")

                engine = engine.execution_options(**{_sqlite.TRANSACTIONAL_DDL_OPTION: True})
            elif dialect == "mysql":
                engine = engine.execution_options(schema_translate_map={"public": None})

                @event.listens_for(engine, "connect")
                def mysql_connect(connection, _record):
                    with connection.cursor() as cursor:
                        if not args.get("ssl_disabled", False):
                            cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                            cipher = cursor.fetchone()
                            if not cipher or not cipher[1]:
                                raise RuntimeError(
                                    "MySQL TLS is required by the selected connection."
                                )
                        cursor.execute("SET time_zone = '+00:00'")
            elif dialect == "mssql":
                engine = engine.execution_options(
                    schema_translate_map={
                        "public": config.attributes.get("metatables_default_schema", "dbo")
                    }
                )
            yield engine
        finally:
            engine.dispose()
