from dataclasses import replace

from sqlalchemy import inspect

from api.backend.integrations.runtime_binding import RuntimeStorageBinding


def test_approved_provider_and_dialect_admission(api_client, engine, source, tmp_path, monkeypatch):
    from tests.database_backend.provider import migration

    configuration = tmp_path / "deployment.yaml"
    configuration.write_text(
        "application_migration_providers:\n  contract: tests.database_backend.provider:migration\n"
    )
    state = api_client.app.state.runtime
    api_client.app.state.runtime = replace(
        state,
        config=replace(state.config, configuration_path=configuration),
        binding=RuntimeStorageBinding(catalog_url=str(engine.url), source_uid=source.uid),
    )
    dialects = migration.supported_dialects
    monkeypatch.setattr(migration, "supported_dialects", ())
    denied = api_client.http.post("/application-migrations/upgrade/", json={"provider": "contract"})
    assert denied.status_code == 409 and "does not declare support" in denied.text
    assert "contract_measurement" not in inspect(engine).get_table_names(schema=None if source.class_type == "sqlite" else source.connection.default_schema)
    monkeypatch.setattr(migration, "supported_dialects", dialects)
    response = api_client.http.post(
        "/application-migrations/upgrade/", json={"provider": "contract"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["revision"] == "contract_0001"
    assert "contract_measurement" in inspect(engine).get_table_names(schema=None if source.class_type == "sqlite" else source.connection.default_schema)
    repeated = api_client.http.post(
        "/application-migrations/upgrade/", json={"provider": "contract"}
    )
    assert repeated.status_code == 200 and not repeated.json()["migrated"], repeated.text
