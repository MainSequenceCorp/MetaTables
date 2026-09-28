"""Lazy independent catalog connection setup."""

from __future__ import annotations

import os
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker


def catalog_database_url() -> str:
    url = os.environ.get("METATABLES_CATALOG_DATABASE_URL")
    if not url:
        raise RuntimeError("METATABLES_CATALOG_DATABASE_URL is required")
    return url


def catalog_engine_url(value: str) -> URL:
    """Select the packaged PostgreSQL driver when the URL omits one."""
    url = make_url(value)
    if url.drivername == "postgresql":
        return url.set(drivername="postgresql+psycopg2")
    return url


def create_catalog_engine(
    url: str | None = None, *, allow_sqlite: bool = False, allow_sqlite_for_tests: bool = False
) -> Engine:
    configured_url = catalog_engine_url(url or catalog_database_url())
    driver = configured_url.get_backend_name()
    if driver != "postgresql" and not ((allow_sqlite or allow_sqlite_for_tests) and driver == "sqlite"):
        raise ValueError("Independent catalog runtime requires PostgreSQL")
    engine = create_engine(configured_url, pool_pre_ping=True, future=True,
                          connect_args={"timeout": 30, "check_same_thread": False} if driver == "sqlite" else {})
    if driver == "sqlite":
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _record):
            connection.isolation_level = None
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA journal_mode=WAL")

        @event.listens_for(engine, "begin")
        def serialize_catalog_transaction(connection):
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    return engine


@contextmanager
def catalog_migration_connection(engine: Engine):
    """Migrate atomically without SQLite table rebuilds cascading into children."""
    with engine.connect() as connection:
        if engine.dialect.name != "sqlite":
            with connection.begin():
                yield connection
            return
        raw = connection.connection.driver_connection
        previous = raw.execute("PRAGMA foreign_keys").fetchone()[0]
        raw.execute("PRAGMA foreign_keys=OFF")
        try:
            with connection.begin():
                # create_catalog_engine emits BEGIN IMMEDIATE. Also support plain
                # SQLAlchemy engines supplied by applications and migration tools.
                if not raw.in_transaction:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield connection
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                    raise RuntimeError("Catalog migration would leave invalid references")
        finally:
            raw.execute(f"PRAGMA foreign_keys={int(previous)}")
def upgrade_catalog(engine: Engine) -> None:
    """Use the same packaged catalog migration history for both engines."""
    from importlib import import_module
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(Path(import_module("api.backend.migrations").__file__).parent))
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def catalog_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)
