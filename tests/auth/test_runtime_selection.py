"""Mode selection changes a worker, never the current process's storage binding."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from metatables.api.app.configuration import DeploymentConfiguration
from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig
from metatables.api.app.runtime_control import RuntimeControl, runtime_instance_id, write_state
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.api.backend.persistence.database import create_catalog_engine
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableGrant,
    PhysicalOperation,
    TimeIndexTable,
    UpdateDetails,
    UpdateNode,
    UpdateRun,
)


@pytest.fixture
def runtime(monkeypatch, tmp_path, stub_git_source):
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    workspace = select_local_workspace(source=stub_git_source,
        values={"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path / "storage")})
    monkeypatch.setattr("metatables.api.app.runtime.resolve_sdk_identity", lambda: LocalIdentity(uuid4(), workspace))
    monkeypatch.setattr("metatables.api.app.runtime.validate_local_listener", lambda config: None)
    config = RuntimeConfig(local_mode=True, developer_mode=True, configuration_path=configuration,
        bind_host="127.0.0.1", bind_port=18473, listener_fd=9, local_token="t" * 48)
    app = create_app(config)
    events = []
    control = RuntimeControl(tmp_path, configuration, lambda: events.append("shutdown"))
    app.state.runtime_control = control
    app.state.validate_hosted_target = lambda: events.append("validated")
    with TestClient(app, base_url="http://127.0.0.1:18473", client=("127.0.0.1", 50000),
                    headers={"X-MetaTables-Local-Token": "t" * 48}) as client:
        response = client.post("/runtime-bootstrap/migrate/")
        assert response.status_code == 200, response.text
        yield SimpleNamespace(client=client, app=app, control=control, events=events,
                              workspace=workspace, configuration=configuration, root=tmp_path)


@pytest.mark.parametrize("value", ["true", "false", "TRUE", "1"])
def test_environment_cannot_activate_local_runtime(tmp_path, value):
    path = tmp_path / "configuration.yaml"
    path.write_text("local_mode_available: false\n")
    env = {"METATABLES_LOCAL_RUNTIME": value, "LOCAL_MODE_AVAILABLE": "true"}
    assert RuntimeConfig.from_environment(env, configuration_path=path).profile == "hosted"
    with pytest.raises(RuntimeError, match="disabled"):
        RuntimeConfig.from_environment(env, local_mode=True, configuration_path=path)
    with pytest.raises(RuntimeError, match="disabled"):
        RuntimeConfig.from_environment(env, developer_mode=True, configuration_path=path)


@pytest.mark.parametrize("content", ['local_mode_available: "true"', 'local_mode_available: 1',
                                    'local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\nunknown: true', '[]', ''])
def test_configuration_is_strict(tmp_path, content):
    path = tmp_path / "configuration.yaml"
    path.write_text(content)
    with pytest.raises(RuntimeError, match="Invalid deployment"):
        DeploymentConfiguration.load(path)


def test_runtime_instance_names_the_binding_not_the_process():
    # MetaTables #14: processes and pods serving one binding report one ID.
    def state(local_mode=False, **changes):
        bootstrap = {"candidate": {"class_type": "timescale_db", "configuration": {
            "host": "db.example.invalid", "database_name": "development"}},
            "uid": "18ed2ff3-4f87-47b7-9160-ead1c942ed1f", "selected_source_uid": None,
            "active": True, "current": ["0008_upload_receipts"]} | changes
        return SimpleNamespace(config=SimpleNamespace(local_mode=local_mode), bootstrap=SimpleNamespace(**bootstrap))

    binding = runtime_instance_id(state())
    assert runtime_instance_id(state()) == binding
    for changed in (state(local_mode=True), state(uid=str(uuid4())), state(active=False),
                    state(current=["0009_next"]), state(candidate={"class_type": "timescale_db",
                        "configuration": {"host": "db.example.invalid", "database_name": "other"}})):
        assert runtime_instance_id(changed) != binding


def test_restart_with_the_same_binding_keeps_open_pages_valid(runtime):
    before = runtime.client.get("/runtime-context/").json()["runtime_instance_id"]
    restarted = create_app(runtime.app.state.runtime.config)
    with TestClient(restarted, base_url="http://127.0.0.1:18473", client=("127.0.0.1", 50000),
                    headers={"X-MetaTables-Local-Token": "t" * 48}) as client:
        assert client.get("/runtime-context/").json()["runtime_instance_id"] == before
        assert client.get("/data-sources/", headers={"X-MetaTables-Runtime-Instance": before}).status_code == 200
        stale = client.get("/data-sources/", headers={"X-MetaTables-Runtime-Instance": "previous-binding"})
        assert stale.status_code == 409


def test_switch_drains_and_hands_off_without_changing_binding(runtime):
    context = runtime.client.get("/runtime-context/").json()
    assert context["local_mode_available"] and context["runtime_switch_available"]
    assert context["runtime_instance_id"] == runtime_instance_id(runtime.app.state.runtime)
    binding = runtime.app.state.runtime.binding
    result = runtime.client.post("/runtime-mode/", json={"mode": "hosted"})
    assert result.status_code == 202, result.text
    assert runtime.events == ["shutdown"]
    assert json.loads((runtime.root / "request.json").read_text()) == {"mode": "hosted"}
    assert runtime.app.state.runtime.binding is binding
    assert runtime.app.state.runtime.config.local_mode
    assert runtime.client.get("/data-sources/").status_code == 503


def test_local_mode_lists_its_catalog_and_has_no_hosted_selection(runtime):
    registered = runtime.client.post("/data-sources/", json={"display_name": "Reporting", "class_type": "postgresql",
        "configuration": {"host": "db.example.invalid", "database_name": "reports", "database_user": "reader"}})
    assert registered.status_code == 201, registered.text
    uid = registered.json()["uid"]
    listed = runtime.client.get("/data-sources/").json()
    assert {row["uid"] for row in listed["results"]} == {uid, str(runtime.workspace.data_source.uid)}
    assert runtime.client.post("/runtime-bootstrap/select/", json={"source_uid": uid}).status_code == 404
    bootstrap = runtime.client.get("/runtime-context/").json()["bootstrap"]
    assert bootstrap["managed_by"] == "settings" and bootstrap["can_configure"] and bootstrap["declaration"] is None
    assert runtime.client.patch(f"/data-sources/{uid}/", json={"display_name": "Reporting warehouse"}).status_code == 200
    assert json.loads((runtime.root / ".local/runtime-data-sources.json").read_text()).keys() == {"local"}


def test_hosted_mode_uses_the_deployment_declared_database(tmp_path, monkeypatch):
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    from metatables.api.app.bootstrap import RuntimeBootstrap
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: false\nruntime_database:\n  engine: timescale_db\n"
                             "  uri_secret: METATABLES_RUNTIME_DATABASE\n  default_schema: public\n")
    secret_uid = uuid4()
    reads = []
    def read_secret(name):
        reads.append(name)
        return secret_uid, "postgresql://metatables_dev:s3cr%40t@tunnel.example.invalid:20989/development"
    monkeypatch.setattr("metatables.api.app.runtime_database.read_secret", read_secret)
    def inspect_without_remote_connection(self):
        self.status, self.error, self.current = "migration_required", None, []
    monkeypatch.setattr(RuntimeBootstrap, "inspect", inspect_without_remote_connection)
    monkeypatch.setattr(RuntimeBootstrap, "migration_descriptor", lambda self: dict(
        current_revisions=[], required_revisions=self.expected, pending_revisions=self.expected,
        migration_status="pending", migration_error=None))
    instances = []
    for _ in range(2):  # Two pods, or one pod restarted, agree on everything.
        app = create_app(RuntimeConfig(local_mode=False, configuration_path=configuration))
        app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4(), is_admin=True)
        with TestClient(app) as client:
            context = client.get("/runtime-context/")
            assert "s3cr" not in context.text
            bootstrap = context.json()["bootstrap"]
            assert bootstrap["managed_by"] == "deployment" and not bootstrap["can_configure"]
            assert bootstrap["declaration"]["uri_secret"] == "METATABLES_RUNTIME_DATABASE"
            assert bootstrap["candidate"]["class_type"] == "timescale_db"
            assert {key: bootstrap["candidate"]["configuration"][key] for key in (
                "host", "port", "database_name", "database_user", "password_secret_uid", "ssl_mode", "default_schema")} == {
                "host": "tunnel.example.invalid", "port": 20989, "database_name": "development",
                "database_user": "metatables_dev", "password_secret_uid": str(secret_uid), "ssl_mode": "require",
                "default_schema": "public"}
            credentials = app.state.runtime.credential_store
            assert credentials.resolve(secret_uid, "database_password") == "s3cr@t"
            for route in ("configure", "migrate", "activate"):
                assert client.post(f"/runtime-bootstrap/{route}/", json={}).status_code in {409, 422}
            assert client.post("/runtime-bootstrap/migrate/").json()["detail"].startswith("The deployment manages")
            assert client.post("/runtime-bootstrap/select/", json={"source_uid": str(uuid4())}).status_code == 404
            instances.append(context.json()["runtime_instance_id"])
    assert instances[0] == instances[1] and reads == ["METATABLES_RUNTIME_DATABASE"] * 2
    assert not (tmp_path / ".local").exists()


def test_registered_sources_can_be_managed_before_runtime_selection(runtime, monkeypatch):
    body = {"display_name": "Reporting", "class_type": "postgresql", "configuration": {
        "host": "db.example.invalid", "database_name": "reports", "database_user": "reader"}}
    created = runtime.client.post("/data-sources/", json=body)
    assert created.status_code == 201, created.text
    uid = created.json()["uid"]
    assert runtime.client.patch(f"/data-sources/{uid}/", json={"display_name": "Reporting warehouse"}).status_code == 200
    observed = []
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", lambda source: observed.append(source.uid))
    assert runtime.client.post(f"/data-sources/{uid}/validate/").status_code == 200
    assert observed == [UUID(uid)]
    page = runtime.client.get("/data-sources/?search=Reporting&limit=1").json()
    assert page["count"] == 1 and page["results"][0]["uid"] == uid
    assert page["results"][0]["status"] == "AVAILABLE"
    assert runtime.client.delete(f"/data-sources/{uid}/").status_code == 204
    assert runtime.client.get(f"/data-sources/{uid}/").status_code == 404
    assert runtime.client.get("/runtime-source-candidates/").status_code == 404


def test_local_password_registration_and_rotation_use_local_credentials(runtime, monkeypatch):
    from mainsequence.client import Secret

    created = []
    from metatables.api.backend.integrations.local_credentials import LocalCredentialStore
    original_create = LocalCredentialStore.create
    def create_credential(self, value, purpose):
        uid = original_create(self, value, purpose)
        created.append((uid, value))
        return uid
    monkeypatch.setattr(LocalCredentialStore, "create", create_credential)
    monkeypatch.setattr(Secret, "create", lambda **kw: pytest.fail("Local mode used SDK Secrets"))
    body = {"display_name": "Reporting", "class_type": "postgresql", "password": "first-password", "configuration": {
        "host": "db.example.invalid", "database_name": "reports", "database_user": "reader"}}
    response = runtime.client.post("/data-sources/", json=body)
    assert response.status_code == 201, response.text
    uid = response.json()["uid"]
    assert response.json()["configuration"]["password_secret_uid"] == str(created[0][0])
    response = runtime.client.patch(f"/data-sources/{uid}/", json={"password": "second-password"})
    assert response.status_code == 200, response.text
    assert response.json()["configuration"]["password_secret_uid"] == str(created[1][0])
    # Local registrations stay in the local catalog; nothing reaches the Hosted registry.
    assert not (runtime.root / ".local/runtime-source-candidates.json").exists()
    assert created[0][1] == "first-password" and created[1][1] == "second-password"


def test_disabled_capability_and_unsupervised_process_cannot_switch(runtime):
    runtime.configuration.write_text("local_mode_available: false\n")
    assert runtime.client.post("/runtime-mode/", json={"mode": "hosted"}).status_code == 403
    assert not runtime.client.get("/runtime-context/").json()["runtime_switch_available"]
    del runtime.app.state.runtime_control
    assert runtime.client.post("/runtime-mode/", json={"mode": "hosted"}).status_code == 403
    assert not runtime.events


@pytest.mark.parametrize("operation", ["discovery", "import"])
def test_missing_source_credential_reports_recovery_and_can_be_replaced(runtime, operation):
    from metatables.api.backend.integrations.credential_store import CredentialStoreError

    # A copied registration can retain a reference that is absent in this catalog.
    response = runtime.client.post("/data-sources/", json={
        "display_name": "Copied source", "class_type": "mssql",
        "storage_access_mode": "read_only", "configuration": {
            "host": "db.example.invalid", "database_name": "reports",
            "database_user": "reader", "password_secret_uid": str(uuid4()),
        },
    })
    assert response.status_code == 201, response.text
    uid = response.json()["uid"]
    if operation == "discovery":
        response = runtime.client.get(f"/data-sources/{uid}/relations/")
    else:
        response = runtime.client.post("/meta-tables/import-from-data-source/", json={
            "data_source_uid": uid, "relation_names": ["orders"],
        })
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {
        "code": "credential_not_found",
        "detail": CredentialStoreError.MESSAGES["credential_not_found"],
    }
    updated = runtime.client.patch(f"/data-sources/{uid}/", json={"password": "replacement-test-password"})
    assert updated.status_code == 200, updated.text
    assert "replacement-test-password" not in updated.text
    source = runtime.app.state.runtime.data_sources.get(UUID(uid), purpose="relation_inspection")
    assert source.connection.password == "replacement-test-password"


def test_migrations_do_not_copy_registrations_from_another_catalog(runtime):
    from metatables.api.backend.persistence.models import DataSource
    uid = str(uuid4())
    candidate = {
        "uid": uid, "display_name": "From another local catalog", "class_type": "mssql",
        "storage_access_mode": "read_only", "status": "AVAILABLE", "is_default": False,
        "created_at": "2026-09-30T10:00:00+00:00", "configuration": {
            "host": "db.example.invalid", "database_name": "reports",
            "database_user": "reader", "password_secret_uid": str(uuid4()),
        },
    }
    (runtime.root / ".local/runtime-source-candidates.json").write_text(json.dumps({uid: candidate}))
    response = runtime.client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 200, response.text
    with runtime.app.state.runtime.bootstrap.factory() as session:
        assert session.get(DataSource, UUID(uid)) is None


def test_switch_failure_restores_admission_and_stale_instance_is_rejected(runtime):
    runtime.control.migrations[uuid4()] = runtime.app.state.runtime.identity.user_uid
    response = runtime.client.post("/runtime-mode/", json={"mode": "hosted"})
    assert response.status_code == 409 and "private" not in response.text
    assert not runtime.control.draining
    assert runtime.client.get("/data-sources/").status_code == 200
    assert runtime.client.get("/data-sources/", headers={"X-MetaTables-Runtime-Instance": "old"}).status_code == 409
    assert not runtime.events and not (runtime.root / "request.json").exists()


def test_switch_rejects_an_inflight_request(runtime):
    runtime.control.active = 1
    assert runtime.client.post("/runtime-mode/", json={"mode": "hosted"}).status_code == 409
    runtime.control.active = 0
    assert not runtime.control.draining and not runtime.events


def test_switch_record_failure_keeps_current_worker_admitting_requests(runtime, monkeypatch):
    def cannot_write(*args):
        raise OSError("full disk")
    monkeypatch.setattr("metatables.api.app.runtime_control.write_state", cannot_write)
    response = runtime.client.post("/runtime-mode/", json={"mode": "hosted"})
    assert response.status_code == 503 and "current mode remains active" in response.text
    assert not runtime.control.draining and runtime.events == []
    assert runtime.client.get("/data-sources/").status_code == 200


def test_migration_connection_holds_runtime_until_released(runtime, monkeypatch):

    engine = create_catalog_engine(runtime.workspace.catalog_url, allow_sqlite=True)
    owner = runtime.app.state.runtime.identity.user_uid
    try:
        with Session(engine) as session:
            table = MetaTable(data_source_uid=runtime.workspace.data_source.uid, kind="relational",
                physical_table_name="version_table", management_mode="platform_managed",
                schema_management_mode="alembic_managed", protect_from_deletion=True,
                provisioning_status="active")
            session.add(table); session.flush()
            uid = table.uid
            session.add(MetaTableGrant(meta_table_uid=uid, principal_kind="user", principal_uid=owner,
                                       access_level="writer"))
            session.commit()
        result = runtime.client.post(f"/meta-tables/{uid}/migration-connection/", json={})
        assert result.status_code == 200, result.text
        lease = result.json()['runtime_lease_uid']
        assert runtime.control.migrations
        assert runtime.client.post("/runtime-mode/", json={"mode": "hosted"}).status_code == 409
        assert runtime.client.post(f"/runtime-migrations/{lease}/release/", json={}).status_code == 200
        assert not runtime.control.migrations
        assert "application_migrations_available" not in runtime.client.get("/runtime-context/").json()
        assert runtime.client.post("/runtime-mode/", json={"mode": "hosted"}).status_code == 202
    finally:
        engine.dispose()


@pytest.mark.parametrize("pending", ["planned", "running", "reconciliation_required", "migration", "update", "run"])
def test_switch_rejects_unfinished_work(runtime, pending):
    engine = create_catalog_engine(runtime.workspace.catalog_url, allow_sqlite=True)
    try:
        with Session(engine) as session:
            table = MetaTable(data_source_uid=runtime.workspace.data_source.uid, kind="time_index",
                physical_table_name="prices", management_mode="platform_managed",
                schema_management_mode="alembic_managed", protect_from_deletion=True,
                provisioning_status="reserved" if pending == "migration" else "active")
            session.add(table); session.flush()
            if pending in {"update", "run"}:
                session.add(TimeIndexTable(meta_table_uid=table.uid, time_index_name="time", index_names=["time"], storage_layout={}))
                session.flush()
                node = UpdateNode(output_table_uid=table.uid, update_hash="fixture")
                session.add(node); session.flush()
                session.add(UpdateDetails(update_uid=node.uid, active_update=True) if pending == "update"
                            else UpdateRun(update_uid=node.uid))
            elif pending != "migration":
                session.add(PhysicalOperation(data_source_uid=table.data_source_uid, meta_table_uid=table.uid,
                    operation_kind="schema_migration", idempotency_key="fixture", status=pending))
            session.commit()
        response = runtime.client.post("/runtime-mode/", json={"mode": "hosted"})
        assert response.status_code == 409, response.text
        assert not runtime.events and not runtime.control.draining
    finally:
        engine.dispose()


def test_supervisor_persists_only_ready_workers_and_rolls_back(monkeypatch, tmp_path):
    import os

    from metatables.api.app.development import DevelopmentSupervisor

    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    children, boots = [], []
    class Child:
        code = None
        def poll(self): return self.code
        def terminate(self): self.code = 0
        def wait(self, **kwargs): return self.code
    def start(command, **kwargs):
        assert not children or children[-1].poll() is not None, "Workers overlapped"
        with os.fdopen(os.dup(int(command[-1]))) as stream:
            boots.append(json.load(stream))
        child = Child(); children.append(child)
        return child
    monkeypatch.setattr("metatables.api.app.development.subprocess.Popen", start)
    supervisor = DevelopmentSupervisor(project_dir=tmp_path, configuration=configuration,
        process_env={},
        listener=SimpleNamespace(fileno=lambda: 999), token="t" * 48, admin_port=19473)
    try:
        assert not supervisor.selection.exists()
        write_state(supervisor.directory / "ready.json", {"mode": "local"})
        assert supervisor.poll() is None
        write_state(supervisor.directory / "request.json", {"mode": "hosted"})
        children[-1].code = 0
        assert supervisor.poll() is None
        assert boots[-1]["mode"] == "hosted"
        assert json.loads(supervisor.selection.read_text())["mode"] == "local"
        children[-1].code = 1
        assert supervisor.poll() is None
        assert boots[-1]["mode"] == "local" and boots[-1]["error"]
        write_state(supervisor.directory / "ready.json", {"mode": "local"})
        assert supervisor.poll() is None
        assert json.loads(supervisor.selection.read_text())["mode"] == "local"
    finally:
        supervisor.close()


@pytest.fixture(autouse=True)
def trusted_platform_admin_for_runtime_lifecycle(monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid, *, local: (frozenset(), True))
