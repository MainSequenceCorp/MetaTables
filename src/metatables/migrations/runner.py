"""Execute application Alembic code in the application's Python process."""

import logging
from contextlib import contextmanager
from threading import RLock
from time import perf_counter

from alembic import command
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect

from metatables.client.endpoint import api_endpoint_scope
from metatables.client.runtime_context import get_runtime_context
from metatables.models.data_source import operation_data_source
from metatables.models.payloads import MetaTableMigrationConnectionRequest

from .connection import migration_engine, require_default_schema_session, version_schema

# Alembic's environment proxies are process-global, including across providers.
execution_lock = RLock()
logger = logging.getLogger(__name__)

# A migration Job often starts while the API is waking or replacing pods; the
# platform took up to 165 s to report it serving (MetaTables #55).
MIGRATION_DISCOVERY_TIMEOUT = 300.0


@contextmanager
def _phase(migration, name):
    started = perf_counter()
    try:
        yield
    finally:
        logger.info("Application migration %s: %s took %.3fs",
                    migration.migration_provider_key, name, perf_counter() - started)


@contextmanager
def prepared_migration(
    migration, *, timeout=None, ttl_seconds=900, stdout=None, reserve_tables=True,
    follow_renames=False,
):
    from . import PreparedAlembicMetaTableMigration, alembic_config_for_provider

    with api_endpoint_scope(discovery_timeout=MIGRATION_DISCOVERY_TIMEOUT):
        started = perf_counter()
        # A migration checks the API's current runtime, never a kept descriptor (#106).
        runtime = get_runtime_context(refresh=True)
        if runtime.dialect not in migration.supported_dialects:
            raise ValueError(f"The application provider does not support {runtime.dialect}.")
        # Models without their own binding reuse this answer instead of asking
        # the API once each (MetaTables #63).
        with operation_data_source(runtime):
            registry = migration.ensure_alembic_registry(timeout=timeout)
            prepared = (
                migration.prepare_for_alembic(timeout=timeout, follow_renames=follow_renames)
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
                current = set(prepared.meta_table_uids)
                superseded = set(prepared.superseded_meta_table_uids)
                provider_uids = [str(uid) for uid in getattr(connection, "meta_table_uids", [])
                                 if str(uid) not in superseded]
                prepared.meta_table_uids = list(dict.fromkeys([*prepared.meta_table_uids, *provider_uids]))
                if reserve_tables:
                    # Provider tables that are no longer models were removed on purpose.
                    prepared.removed_meta_table_uids = [
                        uid for uid in provider_uids if uid not in current
                    ]
                config = alembic_config_for_provider(
                    migration, sqlalchemy_url=connection.uri, stdout=stdout, output_buffer=stdout
                )
                config.attributes["metatables_migration_tls"] = getattr(connection, "tls", None)
                config.attributes["metatables_default_schema"] = getattr(
                    connection, "default_schema", None
                )
                logger.info("Application migration %s: preparation took %.3fs",
                            migration.migration_provider_key, perf_counter() - started)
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


def _model_schema(table, connection, config):
    schema = table.schema
    if schema in (None, "public"):
        schema = (
            None
            if connection.dialect.name in {"sqlite", "mysql"}
            else config.attributes.get("metatables_default_schema") or schema
        )
    return schema


def _model_presence(connection, migration, config):
    """One table inventory per schema; retain has_table semantics for other objects."""
    inspector = inspect(connection)
    inventories = {}
    present = {}
    for model in dict.fromkeys(migration.metatable_models):
        table = model.__table__
        schema = _model_schema(table, connection, config)
        if schema not in inventories:
            inventories[schema] = set(inspector.get_table_names(schema=schema))
        # Views/temporary tables must still block adoption of unversioned storage.
        present[model] = table.name in inventories[schema] or inspector.has_table(
            table.name, schema=schema
        )
    connection.rollback()
    return present


def _present_models(migration, prepared, presence):
    """UIDs of the provider's current models present in this pass."""
    return {
        uid
        for model, uid in zip(
            dict.fromkeys(migration.metatable_models), prepared.meta_table_uids, strict=False
        )
        if presence[model]
    }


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
        with _phase(migration, "total"), prepared_migration(
            migration,
            timeout=timeout,
            ttl_seconds=ttl_seconds,
            stdout=stdout,
            reserve_tables=operation != "current",
            follow_renames=operation == "upgrade",
        ) as (prepared, config):
            connection_started = perf_counter()
            with migration_engine(config) as engine, engine.connect() as connection:
                require_default_schema_session(connection, migration, config)
                before = _heads(connection, migration, config)
                logger.info("Application migration %s: database setup took %.3fs",
                            migration.migration_provider_key, perf_counter() - connection_started)
                config.attributes["connection"] = connection
                if operation == "current":
                    command.current(config, verbose=verbose)
                    return {"revisions": list(before), "data_source_uid": prepared.data_source_uid}
                with _phase(migration, "table presence before Alembic"):
                    presence = _model_presence(connection, migration, config)
                    if operation == "upgrade" and not before and any(presence.values()):
                        raise RuntimeError(
                            "Unversioned application tables exist; reconcile them before migration."
                        )
                    present = _present_models(migration, prepared, presence)
                with _phase(migration, "Alembic execution"):
                    getattr(command, operation)(config, revision)
                    after = _heads(connection, migration, config)
                # Tables this run dropped, such as on downgrade, were removed on purpose;
                # a table that was already missing is not (MetaTables #50).
                with _phase(migration, "table presence after Alembic"):
                    presence = _model_presence(connection, migration, config)
                    dropped = present - _present_models(migration, prepared, presence)
            # The physical connection is closed before HTTP finalization (SQLite
            # and catalog locks must not be held across this request).
            with _phase(migration, "table renames"):
                # A table this run renamed keeps its MetaTable under the new name (ADR 0037).
                # A renamed column keeps what the catalog holds about it (ADR 0039).
                prepared.renamed_tables, prepared.renamed_columns = migration.recognized_renames(
                    prepared, heads=after, downgrade=operation == "downgrade", config=config
                )
            prepared.removed_meta_table_uids = list(dict.fromkeys([
                *prepared.removed_meta_table_uids,
                *sorted(dropped - set(prepared.renamed_tables)),
            ]))
            actual_revision = ",".join(sorted(after)) or None
            with _phase(migration, "catalog finalization"):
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
                "renamed_tables": {uid: {"from": old, "to": new}
                                   for uid, (old, new) in prepared.renamed_tables.items()},
                "renamed_columns": prepared.renamed_columns,
                "corrected_time_indexes": prepared.corrected_time_indexes,
                "meta_table_uids": prepared.meta_table_uids,
            }
