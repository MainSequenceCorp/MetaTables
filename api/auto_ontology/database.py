"""Auto Ontology's tables in MetaTables' own database: preparing and filling them (ADR 0038).

They are in one schema, ``auto_ontology``. Auto Ontology connects with a login that can use this
schema and nothing else of the database. Its password comes from MetaTables' own, as every
caller's does, so there is no second Secret.

``jobs/upgrade_auto_ontology.py`` and ``jobs/refresh_auto_ontology.py`` run these.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Each table's schema and name, with its columns' names, types and whether they can be null.
Sent = dict[tuple[str, str], list[tuple[str, str, bool]]]

# Reserved: no namespace can have this name.
SCHEMA = "auto_ontology"
# One per database server, as ``mt_owner`` is.
LOGIN = "mt_auto_ontology"
# The most connections Auto Ontology may hold on the server, so it cannot take MetaTables'.
CONNECTIONS = 40
MIGRATIONS = Path(__file__).parent / "migrations"
# The one account Auto Ontology has: it accepts zones only from an account with the role admin.
SERVICE_USER = "metatables"
# Nothing listens there. Without an address of its own, Auto Ontology would send what it
# embeds, which is table and column names and descriptions, to a public model service.
NO_MODEL = "http://127.0.0.1:9/v1"

# Auto Ontology's web page creates these tables, and there is none here. These are the columns
# its API reads, as in frontend/prisma/schema.prisma.
PAGE_TABLES = f"""
CREATE TABLE IF NOT EXISTS {SCHEMA}."user" (
    id text PRIMARY KEY, name text NOT NULL, email text NOT NULL UNIQUE, role text);
CREATE TABLE IF NOT EXISTS {SCHEMA}.configurations (
    key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS {SCHEMA}.acronyms (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL UNIQUE,
    description text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS {SCHEMA}.prompts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), content text NOT NULL DEFAULT '');
"""


def settings_of(target) -> dict[str, str]:
    """MetaTables' database and Auto Ontology's login in it, as Auto Ontology and libpq read them."""
    if target.candidate["class_type"] not in ("postgresql", "timescale_db"):
        raise RuntimeError("Auto Ontology keeps its tables in MetaTables' database, which must be PostgreSQL.")
    source = target.backend.source.connection
    values = {"POSTGRES_HOST": source.host, "POSTGRES_PORT": str(source.port),
              "POSTGRES_DATABASE": source.database_name, "POSTGRES_USER": LOGIN,
              "POSTGRES_PASSWORD": target.backend.access.password(LOGIN), "PGSSLMODE": source.ssl_mode}
    for name, text in (("PGSSLROOTCERT", source.tls_ca_certificate), ("PGSSLCERT", source.tls_client_certificate),
                       ("PGSSLKEY", source.tls_client_key)):
        if text:  # libpq takes a file. mkstemp makes one that only this user can read.
            descriptor, values[name] = tempfile.mkstemp(prefix="auto-ontology-tls-", suffix=".pem")
            with os.fdopen(descriptor, "w") as file:
                file.write(text)
    return values


def admit(connection, password: str) -> None:
    """Create the schema and the login, as MetaTables' own login. Changes nothing when repeated."""
    from sqlalchemy import text

    role = connection.execute(text(
        "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls "
        "FROM pg_roles WHERE rolname = :login"), {"login": LOGIN}).scalar()
    if role:
        raise RuntimeError(f"The database login {LOGIN} has more rights than Auto Ontology may have. Remove them.")
    if role is None:
        connection.exec_driver_sql(f"CREATE ROLE {LOGIN} NOLOGIN")
    connection.execute(text(f"ALTER ROLE {LOGIN} LOGIN CONNECTION LIMIT {CONNECTIONS} PASSWORD :password"),
                       {"password": password})
    database = connection.exec_driver_sql("SELECT quote_ident(current_database())").scalar()
    # Auto Ontology names its tables without a schema.
    connection.exec_driver_sql(f"ALTER ROLE {LOGIN} IN DATABASE {database} SET search_path TO {SCHEMA}")
    if not connection.execute(text("SELECT has_database_privilege(:login, current_database(), 'CONNECT')"),
                              {"login": LOGIN}).scalar():
        connection.exec_driver_sql(f"GRANT CONNECT ON DATABASE {database} TO {LOGIN}")
    if connection.execute(text(
            "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
            "WHERE c.relnamespace = to_regnamespace(:schema) AND r.rolname <> :login)"),
            {"schema": SCHEMA, "login": LOGIN}).scalar():
        raise RuntimeError(f"The database schema {SCHEMA} already holds other tables. Move them: Auto Ontology needs it.")
    connection.exec_driver_sql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    connection.exec_driver_sql(f"GRANT USAGE, CREATE ON SCHEMA {SCHEMA} TO {LOGIN}")


def configure(settings: dict[str, str] | None = None) -> None:
    """Set what Auto Ontology reads from its process. Call it before importing any of it."""
    if settings is None:
        from metatables.api.app.bootstrap import declared_target

        with declared_target() as target:
            settings = settings_of(target)
    os.environ.update(settings, DEFAULT_MODELS_ENDPOINT=NO_MODEL, PARSE_ENDPOINT=NO_MODEL,
                      AUTO_ONTOLOGY_PG_POOL_SIZE="4", AUTO_ONTOLOGY_PG_MAX_OVERFLOW="4")

    from auto_ontology.infra import postgres

    # It expects a database of its own, with its tables in ``public`` and its web page's in
    # ``frontend``. Both are here in the one schema. First, because other modules copy the name.
    postgres.FRONTEND_SCHEMA = SCHEMA
    from auto_ontology import vdb
    from auto_ontology.dal import schema_version, session
    from auto_ontology.utils import embedding

    vdb.VDB_SCHEMA = SCHEMA
    create_engine, text = session.create_engine, schema_version.text

    def in_our_schema(url, **options):
        options["connect_args"] = {**options["connect_args"], "options": f"-c search_path={SCHEMA}"}
        return create_engine(url, **options)

    session.create_engine = in_our_schema
    schema_version.text = lambda statement: text(statement.replace("public.", f"{SCHEMA}."))
    # Its package leaves the migrations out, and it does not start without them.
    schema_version._REPO_ROOT = MIGRATIONS
    # A write also embeds what it wrote, and fails when it cannot. Without a model there is
    # nothing to embed, and names and descriptions are found without it.
    with_model = embedding.embed_rows

    def embed_nothing(rows, params, *, what):
        return []

    for module in list(sys.modules.values()):
        if getattr(module, "embed_rows", None) is with_model:
            module.embed_rows = embed_nothing


def upgrade() -> None:
    """Bring Auto Ontology's tables to the version this release needs."""
    from metatables.api.app.bootstrap import declared_target

    with declared_target() as target:
        settings = settings_of(target)
        target.engine.hide_parameters = True  # the password is one
        with target.engine.begin() as connection:
            admit(connection, settings["POSTGRES_PASSWORD"])
    configure(settings)
    import psycopg
    from alembic import command
    from alembic.config import Config
    from auto_ontology.infra.postgres import get_postgres_connection_string

    command.upgrade(Config(str(MIGRATIONS / "alembic.ini")), "head")
    with psycopg.connect(get_postgres_connection_string()) as connection:
        connection.execute(PAGE_TABLES)
        connection.execute(
            f'INSERT INTO {SCHEMA}."user" (id, name, email, role) VALUES (%s, %s, %s, %s) '
            "ON CONFLICT (id) DO UPDATE SET role = EXCLUDED.role",
            (SERVICE_USER, "MetaTables", "metatables@localhost", "admin"))


def read(login: str, schemas: list[str], sent: Sent) -> dict[str, int]:
    """Read the names, columns and keys of the tables that login may read. Reads no rows.

    Only in these schemas: every login can read TimescaleDB's internal tables, and Auto
    Ontology stops at them. It forgets each table a read does not list, and would give it
    new ids afterwards, so the tables MetaTables ``sent`` are listed also when the login
    may not read them.
    """
    if not schemas:  # to Auto Ontology, no schemas means all of them
        return {"tables": 0, "columns": 0}
    configure()
    import pandas as pd
    from auto_ontology.catalog import ingest_catalog
    from auto_ontology.catalog.constants import TableTypes
    from auto_ontology.connectors.registry import create_connector

    connector = create_connector(login, schemas=schemas)
    try:
        tables, columns = connector.get_tables(), connector.get_columns()
        readable = set(zip(tables["table_schema"], tables["table_name"]))
        hidden = {key: value for key, value in sent.items() if key not in readable}
        if hidden:
            more_tables = pd.DataFrame([dict(table_schema=schema, table_name=name, table_type=TableTypes.BASE_TABLE)
                                        for schema, name in hidden])
            more_columns = pd.DataFrame([
                dict(table_schema=schema, table_name=name, column_name=column, data_type=kind,
                     is_nullable=nullable, ordinal_position=position)
                for (schema, name), known in hidden.items()
                for position, (column, kind, nullable) in enumerate(known, 1)])
            connector.get_tables = lambda: pd.concat([tables, more_tables], ignore_index=True)
            connector.get_columns = lambda *_, **__: pd.concat([columns, more_columns], ignore_index=True)
        ingest_catalog(connector)
    finally:
        connector.close()
    return {"tables": len(tables), "columns": len(columns)}
