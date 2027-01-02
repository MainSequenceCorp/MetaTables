from __future__ import annotations

from collections.abc import Callable
from typing import Any


def _render_postgresql_type(type_: Any, autogen_context: Any) -> str | bool:
    """Render a PostgreSQL type as Alembic does on PostgreSQL, whatever dialect authors (#129).

    Only Alembic's PostgreSQL implementation qualifies a subtype, such as JSONB's
    ``astext_type``; another dialect writes its bare ``repr``, which is not imported.
    """
    from alembic.autogenerate.render import _repr_type
    from alembic.ddl.postgresql import PostgresqlImpl
    from sqlalchemy.dialects import postgresql

    impl = PostgresqlImpl(postgresql.dialect(), None, False, None, None, {})
    rendered = impl.render_type(type_, autogen_context)
    if not rendered:
        return False
    autogen_context.imports.add("from sqlalchemy.dialects import postgresql")
    # A type that render_item answers for skips Alembic's variant rendering.
    for dialect, variant in sorted(type_._variant_mapping.items()):
        variant_code = _repr_type(variant, autogen_context, _skip_variants=True)
        rendered += f".with_variant({variant_code}, {dialect!r})"
    return rendered


def run_mainsequence_alembic_env(
    *,
    default_provider: Any | None = None,
    included_schema: Callable[[str | None], bool] | None = None,
) -> None:
    """Run the MetaTables-owned Alembic environment for a MetaTable migration provider."""

    from alembic import context
    from sqlalchemy import event

    from metatables.migrations import apply_mainsequence_migration_role
    from metatables.migrations.authoring import SQLiteAuthoring, render_for_both_dialects
    from metatables.migrations.connection import (
        migration_engine,
        require_default_schema_session,
        require_namespaces,
    )
    from metatables.migrations.sqlite import (
        AUTO_BATCH_OPTION,
        TRANSACTIONAL_DDL_OPTION,
        check_foreign_keys,
        preserve_columns,
    )

    def migration_provider() -> Any:
        provider = context.config.attributes.get("mainsequence_migration_provider")
        if provider is not None:
            return provider
        if default_provider is None:
            raise RuntimeError(
                "No MainSequence MetaTable migration provider is configured. "
                "Pass default_provider from the scaffolded env.py or set "
                "context.config.attributes['mainsequence_migration_provider']."
            )
        return default_provider

    def schema_is_included(schema_name: str | None) -> bool:
        if included_schema is None:
            return True
        return bool(included_schema(schema_name))

    def uses_named_schemas() -> bool:
        migration = migration_provider()
        if migration.version_table_schema is not None:
            return True
        return any(
            getattr(table, "schema", None) is not None
            for table in migration.target_metadata.tables.values()
        )

    authoring: SQLiteAuthoring | None = None  # set on SQLite, the only lossy authoring target

    def compare_type(_context, inspected, model, _inspected_type, model_type) -> bool | None:
        return authoring.compare_type(inspected, model, model_type) if authoring else None

    def process_revision_directives(_context, _revision, directives) -> None:
        if authoring and authoring.autogenerating:
            for script in directives:
                authoring.restore_previous_state(script)

    def include_name(name: str | None, type_: str, parent_names: dict[str, Any]) -> bool:
        if type_ == "schema":
            # Alembic asks about schemas first, and only to autogenerate.
            migration_provider().require_autogenerate_target()
            if authoring and not authoring.autogenerating:
                authoring.start_autogenerating()
            # Another application's tables are not read, so nothing is proposed for them (#125).
            return schema_is_included(name) and migration_provider().include_name(name, type_, parent_names)
        schema_name = parent_names.get("schema_name") if parent_names else None
        if not schema_is_included(schema_name):
            return False
        return migration_provider().include_name(name, type_, parent_names)

    def include_object(
        object_: Any,
        name: str | None,
        type_: str,
        reflected: bool,
        compare_to: Any,
    ) -> bool:
        if not schema_is_included(getattr(object_, "schema", None)):
            return False
        return migration_provider().include_object(
            object_,
            name,
            type_,
            reflected,
            compare_to,
        )

    def render_item(type_, obj, autogen_context):
        # An encrypted column is plain text in the database (ADR 0025); the revision
        # never needs the client's type or its Secret.
        from metatables.models.encryption import EncryptedString

        if type_ != "type":
            return False
        if isinstance(obj, EncryptedString):
            return "sa.Text()"
        return _render_postgresql_type(obj, autogen_context)

    rollbacks: list[Any] = []

    def record_rollback(connection) -> None:
        rollbacks.append(connection)

    def settle_revision_transaction(*, ctx, step, **_kwargs) -> None:
        # Alembic calls this after it writes each revision's version row. That row must
        # not be committed for work the revision rolled back.
        if rollbacks:
            ctx.connection.rollback()
            raise RuntimeError(
                f"Revision {step.up_revision_id} rolled back the migration transaction, "
                "discarding its uncommitted work, so it is not recorded. To recover from an "
                "error inside a revision, use op.get_bind().begin_nested()."
            )
        # A revision's own commit() ends the transaction Alembic began, on any dialect.
        # What follows, this version row included, would be rolled back on close. Hand
        # Alembic that transaction, as its autocommit_block does, to commit or roll back.
        if ctx._transaction is not None and not ctx._transaction.is_active:
            ctx._transaction = ctx.connection.get_transaction()

    def configure_kwargs(connection=None) -> dict[str, Any]:
        migration = migration_provider()
        return {
            "target_metadata": migration.target_metadata,
            "render_item": render_item,
            "version_table": migration.version_table,
            "version_table_schema": context.config.attributes.get(
                "metatables_version_table_schema", migration.version_table_schema),
            "include_schemas": uses_named_schemas(),
            "include_name": include_name,
            "include_object": include_object,
            "compare_type": compare_type,
            "process_revision_directives": process_revision_directives,
            "compare_server_default": True,
            # Generated revisions alter tables in batch blocks: plain ALTERs on
            # PostgreSQL, copy-and-swap on the local SQLite runtime.
            "render_as_batch": True,
            "on_version_apply": settle_revision_transaction,
            AUTO_BATCH_OPTION: connection is not None and connection.dialect.name == "sqlite",
            # One transaction for every revision and the key check, where DDL can roll back
            # (#128). None keeps Alembic's default for the dialect.
            "transactional_ddl": (
                connection.get_execution_options().get(TRANSACTIONAL_DDL_OPTION)
                if connection is not None
                else None
            ),
        }

    def run(connection) -> None:
        nonlocal authoring
        if connection.dialect.name in ("sqlite", "postgresql"):
            render_for_both_dialects(context.get_context())
        if connection.dialect.name == "sqlite":
            preserve_columns(context.get_context().impl)
            authoring = SQLiteAuthoring(context.get_context(), migration_provider().target_metadata)
        event.listen(connection, "rollback", record_rollback)
        try:
            with context.begin_transaction():
                context.run_migrations()
                if connection.dialect.name == "sqlite":
                    check_foreign_keys(connection)
        finally:
            event.remove(connection, "rollback", record_rollback)

    def run_migrations_offline() -> None:
        from sqlalchemy.engine import make_url

        from metatables.compiled_sql.sqlite import DRIVER

        url = make_url(context.config.get_main_option("sqlalchemy.url"))
        context.configure(
            url=url.set(drivername=DRIVER) if url.get_backend_name() == "sqlite" else url,
            **configure_kwargs(),
            literal_binds=True,
        )
        with context.begin_transaction():
            context.run_migrations()

    def run_migrations_online() -> None:
        config = context.config
        connection = config.attributes.get("connection")
        if connection is not None:
            apply_mainsequence_migration_role(connection, config)
            require_default_schema_session(connection, migration_provider(), config)
            require_namespaces(connection, migration_provider())
            context.configure(connection=connection, **configure_kwargs(connection))
            run(connection)
            return

        config.attributes.setdefault("mainsequence_migration_provider", migration_provider())
        with migration_engine(config) as engine, engine.connect() as connection:
            apply_mainsequence_migration_role(connection, config)
            require_default_schema_session(connection, migration_provider(), config)
            context.configure(connection=connection, **configure_kwargs(connection))
            run(connection)

    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()


__all__ = ["run_mainsequence_alembic_env"]
