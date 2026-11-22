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

    from metatables.migrations import apply_mainsequence_migration_role
    from metatables.migrations.connection import migration_engine, require_default_schema_session
    from metatables.migrations.sqlite import (
        AUTO_BATCH_OPTION,
        TRANSACTIONAL_DDL_OPTION,
        check_foreign_keys,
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

    def include_name(name: str | None, type_: str, parent_names: dict[str, Any]) -> bool:
        if type_ == "schema":
            # Alembic asks about schemas first, and only to autogenerate.
            migration_provider().require_autogenerate_target()
            return schema_is_included(name)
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
        from metatables.encryption import EncryptedString

        if type_ != "type":
            return False
        if isinstance(obj, EncryptedString):
            return "sa.Text()"
        return _render_postgresql_type(obj, autogen_context)

    def configure_kwargs(connection=None) -> dict[str, Any]:
        migration = migration_provider()
        return {
            "target_metadata": migration.target_metadata,
            "render_item": render_item,
            "version_table": migration.version_table,
            "version_table_schema": context.config.attributes.get("metatables_version_table_schema", None if connection is not None and connection.dialect.name == "sqlite" else migration.version_table_schema),
            "include_schemas": uses_named_schemas(),
            "include_name": include_name,
            "include_object": include_object,
            "compare_type": True,
            "compare_server_default": True,
            # Generated revisions alter tables in batch blocks: plain ALTERs on
            # PostgreSQL, copy-and-swap on the local SQLite runtime.
            "render_as_batch": True,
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
        owns_transaction = not connection.in_transaction() and connection.get_execution_options().get(
            TRANSACTIONAL_DDL_OPTION
        )
        with context.begin_transaction():
            context.run_migrations()
            if connection.dialect.name == "sqlite":
                check_foreign_keys(connection)
        if owns_transaction and connection.in_transaction():
            # A revision that committed by itself ended Alembic's transaction. What ran
            # after it passed the check and would otherwise be rolled back on close.
            connection.commit()

    def run_migrations_offline() -> None:
        context.configure(
            url=context.config.get_main_option("sqlalchemy.url"),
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
