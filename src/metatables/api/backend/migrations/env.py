"""System migrations use the selected runtime connection or an explicit tool URL."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from metatables.api.backend.persistence.database import (
    catalog_engine_url,
    catalog_migration_connection,
)
from metatables.api.backend.persistence.models import Base


def database_url() -> URL:
    url = context.config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("Supply the runtime connection or an explicit sqlalchemy.url for migration tooling")
    return catalog_engine_url(url)


def run_migrations_offline() -> None:
    context.configure(
        url=database_url(),
        target_metadata=Base.metadata,
        literal_binds=True,
        version_table="metatables_catalog_version", compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    supplied = context.config.attributes.get("connection")
    if supplied is not None:
        context.configure(connection=supplied, target_metadata=Base.metadata, version_table="metatables_catalog_version", compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(database_url(), future=True)
    try:
        with catalog_migration_connection(engine) as connection:
            context.configure(
                connection=connection,
                target_metadata=Base.metadata,
                version_table="metatables_catalog_version", compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
