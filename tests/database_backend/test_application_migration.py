"""Application Alembic environments work against every requested engine."""

from alembic import command
from sqlalchemy import inspect

from metatables.api.backend.backends.migration_connection import migration_connection_description
from metatables.migrations import alembic_config_for_provider


def test_client_provider_and_dialect_admission(api_client, engine, source):
    from tests.database_backend.provider import migration

    assert (
        api_client.http.post(
            "/application-migrations/upgrade/", json={"provider": "contract"}
        ).status_code
        == 404
    )
    connection = migration_connection_description(source)
    config = alembic_config_for_provider(migration, sqlalchemy_url=connection["uri"])
    config.attributes["metatables_migration_tls"] = connection["tls"]
    config.attributes["metatables_default_schema"] = connection["default_schema"]
    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    command.upgrade(config, "head")
    assert inspect(engine).has_table("contract_measurement", schema=schema)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    assert not inspect(engine).has_table("contract_measurement", schema=schema)
