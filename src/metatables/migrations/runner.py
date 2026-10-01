"""Execute application Alembic code in the application's Python process."""

from contextlib import contextmanager
from threading import RLock

from alembic import command
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect

from metatables.endpoint import api_endpoint_scope
from metatables.models import MetaTableMigrationConnectionRequest
from metatables.runtime_context import get_runtime_context

from .connection import migration_engine, version_schema

# Alembic's environment proxies are process-global, including across providers.
execution_lock = RLock()


@contextmanager
def prepared_migration(
    migration, *, timeout=None, ttl_seconds=900, stdout=None, reserve_tables=True
):
    from . import PreparedAlembicMetaTableMigration, alembic_config_for_provider

    with api_endpoint_scope():
        runtime = get_runtime_context()
        if runtime.dialect not in migration.supported_dialects:
            raise ValueError(f"The application provider does not support {runtime.dialect}.")
        registry = migration.ensure_alembic_registry(timeout=timeout)
        prepared = (
            migration.prepare_for_alembic(timeout=timeout)
            if reserve_tables
            else PreparedAlembicMetaTableMigration(
                data_source_uid=str(registry.data_source_uid), meta_table_uids=[]
            )
        )
        with registry.issue_migration_connection(
            MetaTableMigrationConnectionRequest(
                package=migration.package,
                migration_namespace=migration.migration_namespace,
                migration_provider_key=migration.migration_provider_key,
                ttl_seconds=ttl_seconds,
            ),
            timeout=timeout,
        ) as connection:
            if str(connection.data_source_uid) != prepared.data_source_uid:
                raise RuntimeError("Migration connection differs from the selected DataSource.")
            prepared.meta_table_uids = list(
                dict.fromkeys(
                    [*prepared.meta_table_uids, *getattr(connection, "meta_table_uids", [])]
                )
            )
            config = alembic_config_for_provider(
                migration, sqlalchemy_url=connection.uri, stdout=stdout, output_buffer=stdout
            )
            config.attributes["metatables_migration_tls"] = getattr(connection, "tls", None)
            config.attributes["metatables_default_schema"] = getattr(
                connection, "default_schema", None
            )
            yield prepared, config


def _heads(connection, migration, config):
    heads = tuple(
        MigrationContext.configure(
            connection,
            opts={
                "version_table": migration.version_table,
                "version_table_schema": version_schema(config, connection.dialect.name),
            },
        ).get_current_heads()
    )
    connection.rollback()
    return heads


def _require_versioned_storage(connection, migration, config, before):
    if before:
        return
    inspector = inspect(connection)
    for model in migration.metatable_models:
        table = model.__table__
        schema = table.schema
        if schema in (None, "public"):
            schema = (
                None
                if connection.dialect.name in {"sqlite", "mysql"}
                else config.attributes.get("metatables_default_schema") or schema
            )
        if inspector.has_table(table.name, schema=schema):
            raise RuntimeError(
                "Unversioned application tables exist; reconcile them before migration."
            )
    connection.rollback()


def run_migration(
    provider=None,
    *,
    operation="upgrade",
    revision="head",
    timeout=None,
    ttl_seconds=900,
    stdout=None,
    verbose=False,
):
    """Run current/upgrade/downgrade with catalog preparation and reconciliation."""
    from . import AlembicMetaTableMigration, load_alembic_metatable_migration_provider

    if operation not in {"current", "upgrade", "downgrade"}:
        raise ValueError(f"Unsupported migration operation: {operation}")
    with execution_lock, api_endpoint_scope():
        migration = (
            provider
            if isinstance(provider, AlembicMetaTableMigration)
            else load_alembic_metatable_migration_provider(provider)
        )
        with prepared_migration(
            migration,
            timeout=timeout,
            ttl_seconds=ttl_seconds,
            stdout=stdout,
            reserve_tables=operation != "current",
        ) as (prepared, config):
            with migration_engine(config) as engine, engine.connect() as connection:
                before = _heads(connection, migration, config)
                config.attributes["connection"] = connection
                if operation == "current":
                    command.current(config, verbose=verbose)
                    return {"revisions": list(before), "data_source_uid": prepared.data_source_uid}
                if operation == "upgrade":
                    _require_versioned_storage(connection, migration, config, before)
                getattr(command, operation)(config, revision)
                after = _heads(connection, migration, config)
            # The physical connection is closed before HTTP finalization (SQLite
            # and catalog locks must not be held across this request).
            actual_revision = ",".join(sorted(after)) or None
            result = migration.finalize_metatable_catalog(
                prepared=prepared, alembic_revision=actual_revision, timeout=timeout
            )
            return {
                **result.model_dump(mode="json"),
                "provider": migration.migration_provider_key,
                "package": migration.package,
                "migration_namespace": migration.migration_namespace,
                "data_source_uid": prepared.data_source_uid,
                "revision": actual_revision,
                "revisions": list(after),
                "migrated": before != after,
                "meta_table_uids": prepared.meta_table_uids,
            }
