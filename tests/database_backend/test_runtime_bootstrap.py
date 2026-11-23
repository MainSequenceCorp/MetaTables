"""One runtime database: Local configures it in Settings, Hosted's deployment declares it."""

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, inspect

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request, trusted_actor_facts
from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.local_workspace import LocalWorkspace
from metatables.api.backend.persistence.models import DataSource


def test_runtime_bootstrap_is_explicit_and_uses_one_source(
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
    def started_api():
        # An API reads the runtime database when it starts, as each pod does.
        app = create_app(config)
        app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=True)
        app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
            user, True, frozenset(), True
        )
        return app

    app = started_api()
    if not local:
        # The deployment declares the database; the URI Secret holds the login.
        from sqlalchemy.engine import URL

        import metatables.api.app.configuration as deployment
        import metatables.api.app.runtime_database as declared

        uri = URL.create("postgresql" if engine_kind == "timescale_db" else engine_kind,
                         username=engine.url.username, password=source.connection.password,
                         host=engine.url.host, port=source.connection.port, database=engine.url.database)
        uri_uid = uuid4()
        monkeypatch.setattr(declared, "read_secret",
                            lambda name: (uri_uid, uri.render_as_string(hide_password=False)))
        # The disposable server's login stands in for the shared runtime login.
        monkeypatch.setattr(declared, "RUNTIME_LOGIN", engine.url.username)
        configuration.write_text(
            "local_mode_available: false\nruntime_database:\n"
            f"  engine: {engine_kind}\n  uri_secret: METATABLES_RUNTIME_DATABASE\n"
            f"  default_schema: {source.connection.default_schema}\n"
            f"  tls:\n    mode: {'require' if engine_kind == 'mssql' else 'disable'}\n")
        monkeypatch.setattr(deployment, "DEPLOYMENT_CONFIGURATION", configuration)
    client = dict(base_url="http://127.0.0.1:18793", client=("127.0.0.1", 51234),
                  headers={"X-MetaTables-Local-Token": "t" * 48} if local else {})

    def fail_registration(*args):
        raise RuntimeError("interrupted after schema creation")

    with TestClient(app, **client) as http:
        if local:
            response = http.post("/runtime-bootstrap/configure/", json=dict(
                display_name="Runtime test", class_type="sqlite", configuration={"path": engine.url.database}))
            assert response.status_code == 200, response.text
        status = http.get("/runtime-context/").json()["bootstrap"]
        assert status["status"] == "migration_required" and not status["active"], status
        assert not inspect(engine).get_table_names()
        if not local:
            # Settings is read-only: only the deployment migrates and registers.
            for route in ("migrate", "activate"):
                assert http.post(f"/runtime-bootstrap/{route}/").status_code == 409
            from metatables.api.app.bootstrap import BootstrapError, deploy_runtime_database

            event.listen(DataSource, "before_insert", fail_registration)
            try:
                with pytest.raises(BootstrapError):
                    deploy_runtime_database(user)
            finally:
                event.remove(DataSource, "before_insert", fail_registration)
            # A pod reports what it found when it started, so the one started before
            # the Job still does; one starting now finds no registration (#143).
            assert http.get("/runtime-context/").json()["bootstrap"]["status"] == "migration_required"
            with TestClient(started_api(), **client) as restarted:
                status = restarted.get("/runtime-context/").json()["bootstrap"]
            assert status["status"] == "registration_required" and not status["active"]
            # The retry finds the applied migrations and only registers.
            registered = deploy_runtime_database(user)
            assert registered["status"] == "up_to_date" and registered["data_source_uid"]
            assert deploy_runtime_database(user) == registered
        else:
            assert http.post("/runtime-bootstrap/activate/").status_code == 409
            event.listen(DataSource, "before_insert", fail_registration)
            try:
                assert http.post("/runtime-bootstrap/migrate/").status_code == 409
                status = http.get("/runtime-context/").json()["bootstrap"]
                assert status["status"] == "registration_required" and not status["active"]
            finally:
                event.remove(DataSource, "before_insert", fail_registration)
            response = http.post("/runtime-bootstrap/migrate/")
            assert response.status_code == 200 and response.json()["active"], response.text
    if not local:
        # The API rolls out after the deployment's migration Job.
        app = started_api()
    with TestClient(app, **client) as http:
        context = http.get("/runtime-context/").json()
        assert context["bootstrap"]["active"], context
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
        with pytest.raises(RuntimeBindingError, match="not_selected_runtime"):
            provider.get(uuid4())
    import metatables.api.app.bootstrap as bootstrap

    def unexpected_ddl(*args):
        raise AssertionError("Restart must not run migrations")

    monkeypatch.setattr(bootstrap, "upgrade_catalog", unexpected_ddl)
    restarted = create_app(config)
    restarted.dependency_overrides.update(app.dependency_overrides)
    with TestClient(restarted, **client) as http:
        value = http.get("/runtime-context/").json()
        assert value["bootstrap"]["active"]
        assert value["data_source"]["uid"] == context["data_source"]["uid"]
