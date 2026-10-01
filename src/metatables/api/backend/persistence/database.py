"""System-table persistence in the explicitly selected runtime database."""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.backend.persistence import cascade  # register shared catalog deletion semantics


def catalog_engine_url(value: str) -> URL:
    """Select the packaged driver when a test or migration URL omits one."""
    url = make_url(value)
    drivers = {"postgresql": "postgresql+psycopg2", "mysql": "mysql+pymysql", "mssql": "mssql+pyodbc"}
    if url.drivername in drivers:
        return url.set(drivername=drivers[url.drivername])
    return url


def create_catalog_engine(
    url: str | URL, *, allow_sqlite: bool = False, allow_sqlite_for_tests: bool = False, native_values: bool = False
) -> Engine:
    from metatables.api.backend.backends.registry import engine_descriptor
    configured_url = catalog_engine_url(url)
    dialect = configured_url.get_backend_name()
    if dialect == 'sqlite' and not (allow_sqlite or allow_sqlite_for_tests):
        raise ValueError('Runtime SQLite must be explicitly enabled')
    descriptor = engine_descriptor(dialect)
    return descriptor.catalog.create_engine(configured_url, native_values=native_values)


@contextmanager
def catalog_migration_connection(engine: Engine):
    from metatables.api.backend.backends.registry import engine_descriptor
    with engine_descriptor(engine.dialect.name).catalog.migration_connection(engine) as connection:
        yield connection


def migration_config():
    from importlib import import_module
    from pathlib import Path

    from alembic.config import Config
    config = Config()
    config.set_main_option("script_location", str(Path(import_module("metatables.api.backend.migrations").__file__).parent))
    return config


def upgrade_catalog(engine: Engine) -> None:
    """Run the shared migration history with durable bootstrap progress."""
    from metatables.api.backend.operations.bootstrap_migrations import run_catalog_migrations
    run_catalog_migrations(engine, migration_config())


def catalog_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)
