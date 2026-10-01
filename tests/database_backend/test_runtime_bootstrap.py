"""Settings configures, explicitly migrates, registers and activates one database."""

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, inspect

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request, trusted_actor_facts
from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.local_workspace import LocalWorkspace
from metatables.api.backend.persistence.models import DataSource


def test_settings_bootstrap_is_explicit_and_uses_one_source(
    engine, engine_kind, source, tmp_path, monkeypatch
):
    import mainsequence.code_repository_context as sdk
    from mainsequence.client import Secret

    import metatables.api.app.runtime as runtime

    git = sdk.GitCodeRepositorySourceContext(
        repository_root=tmp_path,
        canonical_repository_identity="https://example.test/project",
        repository_branch="unregistered-test",
        repository_ref="refs/heads/unregistered-test",
        commit_sha="a" * 40,
    )
    user = uuid4()
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    local = engine_kind == "sqlite"
    identity = (
        LocalIdentity(user, LocalWorkspace(uuid4(), git, Path(engine.url.database)))
        if local
        else None
    )
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    monkeypatch.setattr(runtime, "validate_local_listener", lambda config: None)
    monkeypatch.setattr(sdk, "validate_git_source_context", lambda: git)
    monkeypatch.setattr(
        Secret,
        "get_by_uid",
        lambda uid, **kwargs: SimpleNamespace(value=SecretStr(source.connection.password)),
    )
    config = RuntimeConfig(
        local_mode=local,
        bind_host="127.0.0.1",
        bind_port=18793,
        local_token="t" * 48 if local else None,
        listener_fd=9 if local else None,
        configuration_path=configuration,
    )
    app = create_app(config)
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=True)
    app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
        user, True, frozenset(), True
    )
    if local:
        settings = {"path": engine.url.database}
    else:
        settings = dict(
            host=engine.url.host,
            port=source.connection.port,
            database_name=engine.url.database,
            database_user=engine.url.username,
            password_secret_uid=str(uuid4()),
            default_schema=source.connection.default_schema,
        )
        settings.update(
            dict(encrypt=True, trust_server_certificate=True)
            if engine_kind == "mssql"
            else dict(ssl_mode="disable")
        )
    candidate = dict(display_name="Runtime test", class_type=engine_kind, configuration=settings)
    with TestClient(
        app,
        base_url="http://127.0.0.1:18793",
        client=("127.0.0.1", 51234),
        headers={"X-MetaTables-Local-Token": "t" * 48} if local else {},
    ) as http:
        response = http.post("/runtime-bootstrap/configure/", json=candidate)
        assert response.status_code == 200 and response.json()["status"] == "migration_required", (
            response.text
        )
        assert not inspect(engine).get_table_names()
        assert http.post("/runtime-bootstrap/activate/").status_code == 409

        def fail_registration(*args):
            raise RuntimeError("interrupted after schema creation")

        event.listen(DataSource, "before_insert", fail_registration)
        try:
            assert http.post("/runtime-bootstrap/migrate/").status_code == 409
            status = http.get("/runtime-context/").json()["bootstrap"]
            assert status["status"] == "registration_required" and not status["active"]
        finally:
            event.remove(DataSource, "before_insert", fail_registration)
        response = http.post("/runtime-bootstrap/migrate/")
        assert response.status_code == 200 and response.json()["active"], response.text
        context = http.get("/runtime-context/").json()
        assert context["data_source"]["class_type"] == engine_kind
        assert context["bootstrap"]["migration_status"] == "up_to_date"
        sources = http.get("/data-sources/").json()
        assert (
            sources["count"] == 1 and sources["results"][0]["uid"] == context["data_source"]["uid"]
        )
        assert http.get("/meta-tables/").status_code == 200
        # Execution rejects another source before requesting its Secret.
        from metatables.api.backend.integrations.catalog_data_sources import (
            CatalogDataSourceProvider,
        )
        from metatables.api.backend.integrations.runtime_binding import RuntimeBindingError

        state = app.state.runtime

        def forbidden_secret(uid, purpose):
            raise AssertionError("A non-selected source must never resolve credentials")

        provider = CatalogDataSourceProvider(
            state.bootstrap.factory, SimpleNamespace(resolve=forbidden_secret), binding=state.binding
        )
        import pytest

        with pytest.raises(RuntimeBindingError, match="not_selected_runtime"):
            provider.get(uuid4())
    import metatables.api.app.bootstrap as bootstrap

    def unexpected_ddl(*args):
        raise AssertionError("Restart must not run migrations")

    monkeypatch.setattr(bootstrap, "upgrade_catalog", unexpected_ddl)
    restarted = create_app(config)
    restarted.dependency_overrides.update(app.dependency_overrides)
    with TestClient(
        restarted,
        base_url="http://127.0.0.1:18793",
        client=("127.0.0.1", 51234),
        headers={"X-MetaTables-Local-Token": "t" * 48} if local else {},
    ) as http:
        value = http.get("/runtime-context/").json()
        assert value["bootstrap"]["active"]
        assert value["data_source"]["uid"] == context["data_source"]["uid"]
