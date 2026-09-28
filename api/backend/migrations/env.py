"""Catalog migration environment requiring an explicit catalog URL."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from api.backend.persistence.database import catalog_engine_url, catalog_migration_connection
from api.backend.persistence.models import Base


def database_url() -> URL:
    url = os.environ.get("METATABLES_CATALOG_DATABASE_URL")
    if not url:
        raise RuntimeError("METATABLES_CATALOG_DATABASE_URL is required for catalog migrations")
    return catalog_engine_url(url)


def run_migrations_offline() -> None:
    context.configure(
        url=database_url(),
        target_metadata=Base.metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    supplied = context.config.attributes.get("connection")
    if supplied is not None:
        context.configure(connection=supplied, target_metadata=Base.metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(database_url(), future=True)
    try:
        with catalog_migration_connection(engine) as connection:
            context.configure(
                connection=connection,
                target_metadata=Base.metadata,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
