"""Client Alembic engines, using the selected runtime's connection and TLS."""

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from . import sqlite as _sqlite  # noqa: F401  Registers SQLite DDL and batch rules.
from .tls import migration_tls_arguments


def version_schema(config, dialect):
    schema = config.attributes["mainsequence_migration_provider"].version_table_schema
    if dialect in {"sqlite", "mysql"} and schema in (None, "public"):
        return None
    if dialect == "mssql" and schema in (None, "public"):
        return config.attributes.get("metatables_default_schema", "dbo")
    return schema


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
        engine = create_engine(url, poolclass=NullPool, connect_args=args, hide_parameters=True)
        try:
            if dialect == "sqlite":
                schemas = {table.schema for table in migration.target_metadata.tables.values()}
                schemas.add(migration.version_table_schema)
                if schemas - {None, "public"}:
                    raise ValueError("SQLite supports only the default schema.")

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

                engine = engine.execution_options(schema_translate_map={"public": None})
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
