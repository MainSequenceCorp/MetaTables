"""Real SQLite bootstrap, activation and ordinary API operations in one database."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig
from metatables.api.backend.integrations.local_workspace import LocalWorkspace
from metatables.api.backend.persistence.models import DataSource


@pytest.fixture
def bootstrap_client(tmp_path, monkeypatch):
    import mainsequence.code_repository_context as sdk
    from mainsequence.code_repository_context import GitCodeRepositorySourceContext

    import metatables.api.app.runtime as runtime
    source = GitCodeRepositorySourceContext(repository_root=tmp_path,
        canonical_repository_identity="https://example.test/project", repository_branch="test",
        repository_ref="refs/heads/test", commit_sha="a" * 40)
    path = tmp_path / "runtime.sqlite"
    identity = LocalIdentity(uuid4(), LocalWorkspace(uuid4(), source, path))
    monkeypatch.setattr(runtime, "resolve_sdk_identity", lambda: identity)
    monkeypatch.setattr(runtime, "validate_local_listener", lambda config: None)
    monkeypatch.setattr(sdk, "validate_git_source_context", lambda: source)
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    config = RuntimeConfig(local_mode=True, bind_host="127.0.0.1", bind_port=18793,
        local_token="t" * 48, listener_fd=9, configuration_path=config_file)
    def make():
        return TestClient(create_app(config), base_url="http://127.0.0.1:18793",
            client=("127.0.0.1", 52123), headers={"X-MetaTables-Local-Token": "t" * 48})
    with make() as client:
        yield client, path, make


def test_first_launch_explicit_migration_and_restart(bootstrap_client, monkeypatch):
    client, path, make = bootstrap_client
    context = client.get("/runtime-context/")
    assert context.status_code == 200, context.text
    assert context.json()["bootstrap"]["status"] == "migration_required"
    assert not path.exists()
    assert client.get("/data-sources/").status_code == 200
    assert client.post("/runtime-bootstrap/activate/").status_code == 409
    assert not path.exists()
    response = client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 200, response.text
    assert response.json()["active"] is True
    state = client.app.state.runtime
    assert state.workspace.catalog_path == state.workspace.tables_path == path
    with state.bootstrap.factory() as session:
        row = session.scalar(select(DataSource).where(DataSource.is_runtime.is_(True)))
        assert row.is_default and row.configuration["path"] == str(path)
    context = client.get("/runtime-context/").json()
    assert context["data_source"]["uid"] == str(row.uid)
    assert client.get("/data-sources/").status_code == 200
    assert client.get(f"/data-sources/{row.uid}/").json()["configuration"] is None
    assert client.get(f"/data-sources/{row.uid}/summary/").json()["highlight_fields"] == []
    assert "metatables_catalog_version" in inspect(state.bootstrap.engine).get_table_names()
    assert "alembic_version" not in inspect(state.bootstrap.engine).get_table_names()
    import metatables.api.app.bootstrap as boot
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("Startup must not migrate"))
    with make() as restarted:
        value = restarted.get("/runtime-context/").json()
        assert value["bootstrap"]["active"] is True
        assert value["data_source"]["uid"] == str(row.uid)


def test_legacy_local_runtime_keeps_data_and_credentials_across_branches(bootstrap_client, monkeypatch):
    import json
    from dataclasses import replace
    from uuid import UUID

    import metatables.api.app.bootstrap as boot
    from metatables.api.backend.integrations.local_workspace import select_local_workspace

    client, path, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    original_uid = state.binding.source_uid
    original_workspace = state.workspace
    with state.bootstrap.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE branch_independent_data (value INTEGER)")
        connection.exec_driver_sql("INSERT INTO branch_independent_data VALUES (42)")
    source = client.post("/data-sources/", json={
        "display_name": "External reader", "class_type": "mssql", "storage_access_mode": "read_only",
        "password": "persisted-local-password", "configuration": {
            "host": "db.example.invalid", "database_name": "reports", "database_user": "reader",
        },
    }).json()
    credential_uid = UUID(source["configuration"]["password_secret_uid"])
    saved_path = state.bootstrap.saved_path
    # Simulate the old selection file without modifying the initialized database.
    saved_path.write_text(json.dumps({str(original_workspace.uid): state.bootstrap.candidate}))
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("A branch change must not run migrations"))
    for branch in ("main", "feature/another", "test"):
        git = replace(original_workspace.source, repository_branch=branch,
                      repository_ref=f"refs/heads/{branch}", commit_sha="b" * 40)
        proposed = select_local_workspace(source=git, values={"METATABLES_LOCAL_STORAGE_DIR": str(path.parent / "defaults")})
        assert proposed.database_path != path  # The saved file must take precedence.
        monkeypatch.setattr("metatables.api.app.runtime.resolve_sdk_identity", lambda: replace(state.identity, workspace=proposed))
        monkeypatch.setattr("mainsequence.code_repository_context.validate_git_source_context", lambda: git)
        with make() as restarted:
            current = restarted.app.state.runtime
            assert current.bootstrap.active
            assert current.workspace.database_path == path
            assert current.workspace.uid == original_workspace.uid
            assert current.binding.source_uid == original_uid
            assert restarted.get(f"/data-sources/{source['uid']}/").json()["configuration"]["password_secret_uid"] == str(credential_uid)
            assert current.credential_store.resolve(credential_uid, "database_password") == "persisted-local-password"
            with current.bootstrap.engine.connect() as connection:
                assert connection.exec_driver_sql("SELECT value FROM branch_independent_data").scalar_one() == 42
        saved = json.loads(saved_path.read_text())
        assert list(saved) == ["local"]
        assert saved["local"]["configuration"]["path"] == str(path)
        assert not proposed.database_path.exists()


def test_ambiguous_legacy_local_files_are_not_replaced(bootstrap_client):
    import json

    client, path, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    other = path.parent / "other-runtime.sqlite"
    state.bootstrap.saved_path.write_text(json.dumps({
        str(state.workspace.uid): state.bootstrap.candidate,
        str(uuid4()): {"display_name": "Other legacy file", "class_type": "sqlite", "configuration": {"path": str(other)}},
    }))
    with make() as restarted:
        bootstrap = restarted.app.state.runtime.bootstrap
        assert not bootstrap.active and bootstrap.candidate is None
        assert "Multiple legacy local databases" in bootstrap.error
    assert path.exists() and not other.exists()


def test_unreadable_local_selection_never_falls_back_to_an_empty_file(bootstrap_client):
    client, path, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    client.app.state.runtime.bootstrap.saved_path.write_text("{broken")
    with make() as restarted:
        bootstrap = restarted.app.state.runtime.bootstrap
        assert not bootstrap.active and bootstrap.candidate is None
        assert "cannot be read" in bootstrap.error
    assert path.exists()


@pytest.mark.parametrize("engine", ["postgresql", "timescale_db", "mysql", "mssql"])
def test_local_read_only_registration_uses_catalog_credentials_without_sdk(bootstrap_client, monkeypatch, engine):
    from uuid import UUID

    from mainsequence.client import Secret

    from metatables.api.backend.integrations.catalog_data_sources import resolve_source
    from metatables.api.backend.persistence.models import Credential
    client, _, make = bootstrap_client
    monkeypatch.setattr(Secret, "create", lambda *a, **kw: pytest.fail("Local registration called SDK Secrets"))
    monkeypatch.setattr(Secret, "get_by_uid", lambda *a, **kw: pytest.fail("Local resolution called SDK Secrets"))
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    body = dict(display_name="Read-only source", class_type=engine, storage_access_mode="read_only",
        password="  private-database-password  ", configuration=dict(host="db.example.test", database_name="analytics", database_user="reader"))
    response = client.post("/data-sources/", json=body)
    assert response.status_code == 201, response.text
    row = response.json()
    assert row["can_manage"] and row["storage_access_mode"] == "read_only"
    assert "private-database-password" not in response.text
    state = client.app.state.runtime
    reference = UUID(row["configuration"]["password_secret_uid"])
    with state.bootstrap.factory() as session:
        saved = session.get(DataSource, UUID(row["uid"]))
        assert session.get(Credential, reference) is not None
        bound = state.credential_store.bind(session)
        assert resolve_source(saved, bound, binding=state.binding).connection.password == body["password"]
    url = f"/data-sources/{row['uid']}/"
    observed = []
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", lambda source: observed.append(source))
    assert client.post(url + "validate/").status_code == 200
    assert observed[0].connection.password == body["password"]
    changed = client.patch(url, json={"password": "replacement"})
    assert changed.status_code == 200, changed.text
    next_reference = UUID(changed.json()["configuration"]["password_secret_uid"])
    assert next_reference != reference
    with make() as restarted:
        context = restarted.get("/runtime-context/").json()
        assert context["credential_store"] == {"provider": "local_encrypted", "status": "ready", "error": None}
        assert restarted.get(url).status_code == 200
        assert restarted.app.state.runtime.credential_store.resolve(next_reference, "database_password") == "replacement"
        assert restarted.post(url + "validate/").status_code == 200


def test_missing_local_key_leaves_settings_readable_and_blocks_save(bootstrap_client):
    from metatables.api.backend.persistence.models import CredentialVault
    client, _, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    with state.bootstrap.factory() as session:
        vault = session.get(CredentialVault, 1)
        key = state.credential_store.keys.path(vault.catalog_uid, vault.active_key_id)
    key.unlink()
    with make() as restarted:
        context = restarted.get("/runtime-context/")
        assert context.status_code == 200
        assert context.json()["credential_store"]["status"] == "unavailable"
        response = restarted.post("/data-sources/", json=dict(display_name="Read-only", class_type="postgresql", password="do-not-leak",
            storage_access_mode="read_only", configuration=dict(host="db.test", database_name="db", database_user="reader")))
        assert response.status_code == 503 and "do-not-leak" not in response.text
        assert "missing or locked" in response.text
        assert not key.exists()


def _lock(monkeypatch, *, lost=False):
    """A bootstrap lock whose connection is lost before commit, or dropped at release."""
    from contextlib import contextmanager

    from metatables.api.backend.backends import catalog

    class Connection:
        def exec_driver_sql(self, statement):
            if lost or statement != "SELECT 1":
                raise ConnectionError("SSL SYSCALL error: EOF detected")

    released = []

    class Lock(catalog.HeldLock):
        def __init__(self):
            super().__init__(Connection(), "SELECT release", interval=3600)
            self.lost = ConnectionError("SSL SYSCALL error: EOF detected") if lost else None

        def release(self):
            super().release()  # The dropped connection only warns.
            released.append(True)

    @contextmanager
    def bootstrap_lock(self, engine):
        lock = Lock()
        try:
            yield lock
        finally:
            lock.release()

    monkeypatch.setattr(catalog.SQLiteCatalog, "bootstrap_lock", bootstrap_lock)
    return released


def test_a_lock_lost_before_commit_fails_without_registering(bootstrap_client, monkeypatch):
    """MetaTables #65: the bootstrap stops before commit when its lock is gone."""
    client, path, _ = bootstrap_client
    _lock(monkeypatch, lost=True)
    response = client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 409 and "BootstrapLockLost" in response.text
    assert not client.get("/runtime-context/").json()["bootstrap"]["active"]
    with client.app.state.runtime.bootstrap.factory() as session:
        assert session.scalar(select(DataSource)) is None


def test_a_lock_connection_dropped_after_commit_keeps_the_migration(bootstrap_client, monkeypatch):
    """MetaTables #65: a dropped lock connection after commit is a warning, not a failure."""
    client, path, _ = bootstrap_client
    released = _lock(monkeypatch)
    response = client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 200, response.text
    assert response.json()["active"] is True and released == [True]


def test_failed_migration_never_activates(bootstrap_client, monkeypatch):
    client, path, _ = bootstrap_client
    import metatables.api.app.bootstrap as boot
    def fail(engine):
        raise RuntimeError("private password must not leak")
    monkeypatch.setattr(boot, "upgrade_catalog", fail)
    response = client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 409
    assert "private password" not in response.text
    assert not client.get("/runtime-context/").json()["bootstrap"]["active"]
    assert client.get("/data-sources/").status_code == 200


def test_migration_comparison_does_not_initialize_a_missing_database(bootstrap_client, monkeypatch):
    import metatables.api.app.bootstrap as boot
    client, path, _ = bootstrap_client
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("Reading migration status must not migrate"))
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["current_revisions"] == []
    assert descriptor["required_revisions"] == ["0024_namespace_schemas"]
    assert descriptor["pending_revisions"] == ["0001_initial", "0002_security_model", "0003_run_log_capture", "0004_historical_run_graphs", "0005_database_access", "0006_local_credentials", "0007_external_relation_names", "0008_upload_receipts", "0009_timescale_policies", "0010_cascade_targets", "0011_table_search", "0012_table_creator", "0013_security_check", "0014_access_roles", "0015_namespace_creator", "0016_table_namespaces", "0017_branch_principals", "0018_update_invocations", "0019_invocation_node_runner", "0020_run_trace_ids", "0021_owning_branch", "0022_drop_table_search", "0023_table_concepts", "0024_namespace_schemas"]
    assert descriptor["migration_status"] == "pending"
    assert not path.exists()


def test_migration_comparison_reads_database_changes_after_activation(bootstrap_client, monkeypatch):
    import metatables.api.app.bootstrap as boot
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    manager = client.app.state.runtime.bootstrap
    assert manager.current == ["0024_namespace_schemas"]
    with manager.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE metatables_catalog_version SET version_num='0001_initial'")
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("Refreshing must not migrate"))
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["current_revisions"] == ["0001_initial"]
    assert descriptor["required_revisions"] == ["0024_namespace_schemas"]
    assert descriptor["pending_revisions"] == ["0002_security_model", "0003_run_log_capture", "0004_historical_run_graphs", "0005_database_access", "0006_local_credentials", "0007_external_relation_names", "0008_upload_receipts", "0009_timescale_policies", "0010_cascade_targets", "0011_table_search", "0012_table_creator", "0013_security_check", "0014_access_roles", "0015_namespace_creator", "0016_table_namespaces", "0017_branch_principals", "0018_update_invocations", "0019_invocation_node_runner", "0020_run_trace_ids", "0021_owning_branch", "0022_drop_table_search", "0023_table_concepts", "0024_namespace_schemas"]
    assert descriptor["migration_status"] == "pending"
    assert descriptor["active"] is True


def test_the_data_path_descriptor_answers_from_memory(bootstrap_client, monkeypatch):
    # Clients ask for it before every transfer: it reads no file, migration history,
    # catalog row or platform service (MetaTables #106).
    import sqlalchemy as sa
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    import metatables.api.app.routes.runtime_context as route
    from metatables.api.app.configuration import DeploymentConfiguration
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    full = client.get("/runtime-context/").json()
    statements = []

    def statement(*args):
        statements.append(args[2])

    for owner, name in ((DeploymentConfiguration, "load"), (MigrationContext, "configure"),
                        (ScriptDirectory, "from_config"), (route, "cached_environment"),
                        (route, "cached_agent")):
        monkeypatch.setattr(owner, name, lambda *a, _name=name, **k: pytest.fail(f"{_name} on the data path"))
    sa.event.listen(sa.engine.Engine, "before_cursor_execute", statement)
    try:
        response = client.get("/runtime-context/", params={"transfer_contract": 1})
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", statement)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    context = response.json()
    assert statements == []
    assert context["data_source"] == full["data_source"]
    assert (context["dialect"], context["paramstyle"]) == ("sqlite", "qmark")
    assert context["default_schema"] == full["default_schema"]
    assert context["transfer_limits"]["version"] == 1
    assert context["runtime_instance_id"] == full["runtime_instance_id"]
    assert not {"bootstrap", "credential_store", "hosted_environment", "hosted_agent"} & context.keys()
    # Clients since 0.1.62 parse it with this same model.
    from metatables.contracts.runtime import RuntimeContext
    assert RuntimeContext.model_validate(context).require_sql_dialect() == ("sqlite", "qmark")


def test_migration_comparison_reads_new_files_without_restarting(bootstrap_client, monkeypatch, tmp_path):
    import shutil
    from pathlib import Path

    from alembic.config import Config

    import metatables.api.app.bootstrap as boot
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    root = tmp_path / "new_migrations"
    original = Path(boot.migration_config().get_main_option("script_location"))
    shutil.copytree(original / "versions", root / "versions")
    (root / "versions/0007_pending.py").write_text(
        "revision = '0007_pending'\ndown_revision = '0024_namespace_schemas'\n"
        "branch_labels = None\ndepends_on = None\n")
    configuration = Config()
    configuration.set_main_option("script_location", str(root))
    monkeypatch.setattr(boot, "migration_config", lambda: configuration)
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("Reading files must not migrate"))
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["current_revisions"] == ["0024_namespace_schemas"]
    assert descriptor["required_revisions"] == ["0007_pending"]
    assert descriptor["pending_revisions"] == ["0007_pending"]
    assert descriptor["migration_status"] == "pending"
    client.app.state.runtime.bootstrap.inspect()
    assert client.app.state.runtime.bootstrap.expected == ["0007_pending"]
    assert client.app.state.runtime.bootstrap.status == "migration_required"
    # The files are loaded once, yet a file added in the same place still shows (#106).
    (root / "versions/0008_later.py").write_text(
        "revision = '0008_later'\ndown_revision = '0007_pending'\n"
        "branch_labels = None\ndepends_on = None\n")
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["pending_revisions"] == ["0007_pending", "0008_later"]


def test_migration_comparison_reports_unknown_revision_and_read_failures(bootstrap_client, monkeypatch):
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    manager = client.app.state.runtime.bootstrap
    with manager.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE metatables_catalog_version SET version_num='future_revision'")
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["current_revisions"] == ["future_revision"]
    assert descriptor["migration_status"] == "incompatible"
    assert descriptor["pending_revisions"] == []
    def fail():
        from sqlalchemy.exc import OperationalError
        raise OperationalError(None, None, RuntimeError("private password must not leak"))
    monkeypatch.setattr(manager.reader, "connect", fail)
    response = client.get("/runtime-context/")
    assert response.status_code == 200
    descriptor = response.json()["bootstrap"]
    assert descriptor["migration_status"] == "unavailable"
    assert descriptor["required_revisions"] == ["0024_namespace_schemas"]
    assert descriptor["migration_error"]
    assert "private password" not in response.text


def test_migration_comparison_does_not_claim_empty_files_are_current(bootstrap_client, monkeypatch, tmp_path):
    from alembic.config import Config

    import metatables.api.app.bootstrap as boot
    client, path, _ = bootstrap_client
    root = tmp_path / "empty_migrations"
    (root / "versions").mkdir(parents=True)
    configuration = Config()
    configuration.set_main_option("script_location", str(root))
    monkeypatch.setattr(boot, "migration_config", lambda: configuration)
    descriptor = client.get("/runtime-context/").json()["bootstrap"]
    assert descriptor["migration_status"] == "unavailable"
    assert descriptor["required_revisions"] == []
    assert descriptor["migration_error"]
    assert not path.exists()


def test_startup_validates_the_schema_once_and_manual_activation_again(bootstrap_client, monkeypatch):
    client, _, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    import metatables.api.backend.operations.catalog_schema as schema
    validate, calls = schema.validate_system_schema, []
    def counted(*args, **kwargs):
        calls.append(1)
        return validate(*args, **kwargs)
    monkeypatch.setattr(schema, "validate_system_schema", counted)
    with make() as restarted:
        assert restarted.get("/runtime-context/").json()["bootstrap"]["active"] is True
        assert len(calls) == 1
        assert restarted.post("/runtime-bootstrap/activate/").status_code == 200
        assert len(calls) == 2


def test_existing_database_activation_checks_schema(bootstrap_client, monkeypatch):
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    candidate = client.get("/runtime-context/").json()["bootstrap"]["candidate"]
    response = client.post("/runtime-bootstrap/configure/", json=candidate)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready" and not response.json()["active"]
    assert client.get("/data-sources/").status_code == 200
    import metatables.api.app.bootstrap as boot
    monkeypatch.setattr(boot, "upgrade_catalog", lambda engine: pytest.fail("Selecting must not migrate"))
    assert client.post("/runtime-bootstrap/activate/").status_code == 200
    engine = client.app.state.runtime.bootstrap.engine
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE grant_audit")
    response = client.post("/runtime-bootstrap/configure/", json=candidate)
    assert response.json()["status"] == "incompatible"
    assert client.post("/runtime-bootstrap/activate/").status_code == 409


def test_shared_sqlite_transaction_commits_and_rolls_back(bootstrap_client):
    from metatables.api.backend.backends.adapters.sqlite_connection import open_sqlite_connection
    from metatables.api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    with state.bootstrap.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE test_values (value INTEGER)")
    with state.bootstrap.factory() as session:
        source = CatalogDataSourceProvider(state.bootstrap.factory, binding=state.binding,
                                          session=session).get(state.binding.source_uid)
        with open_sqlite_connection(source, access="write", operation="insert") as physical:
            physical.cursor().execute("INSERT INTO test_values VALUES (1)")
            physical.commit()
        session.rollback()
    with state.bootstrap.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM test_values")) == 0
    with state.bootstrap.factory() as session:
        source = CatalogDataSourceProvider(state.bootstrap.factory, binding=state.binding,
                                          session=session).get(state.binding.source_uid)
        with open_sqlite_connection(source, access="write", operation="insert") as physical:
            physical.cursor().execute("INSERT INTO test_values VALUES (2)")
            physical.commit()
        session.commit()
    with state.bootstrap.engine.connect() as connection:
        assert connection.scalar(text("SELECT value FROM test_values")) == 2


def test_registration_failure_can_be_retried_without_partial_activation(bootstrap_client):
    from sqlalchemy import event
    client, path, _ = bootstrap_client
    def reject(*args):
        raise RuntimeError("synthetic private credential")
    event.listen(DataSource, "before_insert", reject)
    try:
        result = client.post("/runtime-bootstrap/migrate/")
        assert result.status_code == 409 and "synthetic" not in result.text
        state = client.get("/runtime-context/").json()["bootstrap"]
        assert state["status"] == "registration_required" and not state["active"]
    finally:
        event.remove(DataSource, "before_insert", reject)
    result = client.post("/runtime-bootstrap/migrate/")
    assert result.status_code == 200, result.text
    with client.app.state.runtime.bootstrap.factory() as session:
        assert len(list(session.scalars(select(DataSource)))) == 1


def test_unknown_revision_is_not_migrated_or_activated(bootstrap_client):
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    candidate = state.bootstrap.candidate
    with state.bootstrap.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE metatables_catalog_version SET version_num='future_revision'")
    result = client.post("/runtime-bootstrap/configure/", json=candidate)
    assert result.json()["status"] == "incompatible"
    assert client.post("/runtime-bootstrap/migrate/").status_code == 409
    assert client.post("/runtime-bootstrap/activate/").status_code == 409


def test_pending_bootstrap_remains_owned_by_configuring_caller(bootstrap_client):
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    client, path, _ = bootstrap_client
    candidate = client.get("/runtime-context/").json()["bootstrap"]["candidate"]
    assert client.post("/runtime-bootstrap/configure/", json=candidate).status_code == 200
    client.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(uuid4())
    try:
        descriptor = client.get("/runtime-context/").json()["bootstrap"]
        assert not descriptor["can_configure"] and descriptor["candidate"] is None
        assert client.post("/runtime-bootstrap/migrate/").status_code == 403
        assert client.post("/runtime-bootstrap/configure/", json=candidate).status_code == 403
        assert not path.exists()
    finally:
        client.app.dependency_overrides.clear()


def test_configuration_change_waits_for_requests_and_migration_leases(bootstrap_client):
    client, path, _ = bootstrap_client
    control = client.app.state.runtime_control
    control.active = 1
    try:
        assert client.post("/runtime-bootstrap/migrate/").status_code == 409
        assert not path.exists()
    finally:
        control.active = 0
    control.hold_migration(uuid4(), client.app.state.runtime)
    assert client.post("/runtime-bootstrap/migrate/").status_code == 409
    assert not path.exists()


def test_old_local_store_is_preserved_when_selecting_a_fresh_location(bootstrap_client):
    client, path, _ = bootstrap_client
    earlier = path.parent / "catalog.sqlite"
    earlier.write_bytes(b"existing store must remain untouched")
    candidate = client.get("/runtime-context/").json()["bootstrap"]["candidate"]
    result = client.post("/runtime-bootstrap/configure/", json=candidate)
    assert result.json()["status"] == "incompatible"
    assert client.post("/runtime-bootstrap/migrate/").status_code == 409
    assert not path.exists()
    assert not path.with_name(path.name + ".metatables-scope.json").exists()
    assert earlier.read_bytes() == b"existing store must remain untouched"


def test_existing_empty_file_is_bound_only_on_explicit_initialization(bootstrap_client):
    import json
    client, path, _ = bootstrap_client
    path.touch()
    marker = path.with_name(path.name + ".metatables-scope.json")
    candidate = client.get("/runtime-context/").json()["bootstrap"]["candidate"]
    result = client.post("/runtime-bootstrap/configure/", json=candidate)
    assert result.json()["status"] == "migration_required"
    assert not marker.exists()
    result = client.post("/runtime-bootstrap/migrate/")
    assert result.status_code == 200, result.text
    assert json.loads(marker.read_text()) == {
        "workspace_uid": str(client.app.state.runtime.workspace.uid), "purpose": "runtime"}


def destroy_body(path):
    return {"path": str(path), "confirmation": "DESTROY"}


def test_destroy_local_removes_data_and_selection_without_migrating(bootstrap_client, monkeypatch):
    import json

    import metatables.api.app.bootstrap as boot
    client, path, make = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    old_instance = client.get("/runtime-context/").json()["runtime_instance_id"]
    with state.bootstrap.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE user_data (value INTEGER)")
        connection.exec_driver_sql("INSERT INTO user_data VALUES (42)")
    saved_path = state.bootstrap.saved_path
    saved = json.loads(saved_path.read_text())
    saved["hosted"] = {"display_name": "Unrelated hosted selection"}
    saved_path.write_text(json.dumps(saved))
    other = path.parent / "another-workspace.sqlite"
    other.write_bytes(b"another workspace must survive")
    actual_upgrade = boot.upgrade_catalog
    monkeypatch.setattr(boot, "upgrade_catalog", lambda _: pytest.fail("Destruction must not migrate"))
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "migration_required" and not result.json()["active"]
    assert not path.exists()
    for suffix in ("-wal", "-shm", "-journal", ".metatables-scope.json"):
        assert not path.with_name(path.name + suffix).exists()
    assert json.loads(saved_path.read_text()) == {"hosted": saved["hosted"]}
    assert other.read_bytes() == b"another workspace must survive"
    assert client.get("/data-sources/").status_code == 200
    assert client.get("/runtime-context/").json()["runtime_instance_id"] != old_instance
    with make() as restarted:
        assert restarted.get("/runtime-context/").json()["bootstrap"]["status"] == "migration_required"
        assert not path.exists()
    monkeypatch.setattr(boot, "upgrade_catalog", actual_upgrade)
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    assert "user_data" not in inspect(client.app.state.runtime.bootstrap.engine).get_table_names()


def test_destroy_local_cleans_owned_old_pair_before_initialization(bootstrap_client):
    import json
    client, path, _ = bootstrap_client
    uid = str(client.app.state.runtime.workspace.uid)
    old_files = []
    for purpose in ("catalog", "tables"):
        database = path.parent / f"{purpose}.sqlite"
        for suffix in ("", "-wal", "-shm", "-journal", ".metatables-binding.json"):
            item = database.with_name(database.name + suffix)
            item.write_bytes(b"obsolete development data")
            old_files.append(item)
        marker = database.with_name(database.name + ".metatables-scope.json")
        marker.write_text(json.dumps({"workspace_uid": uid, "purpose": purpose}))
        old_files.append(marker)
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "migration_required"
    assert not path.exists() and not any(item.exists() for item in old_files)
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200


@pytest.mark.parametrize("problem", ["unmarked", "foreign_workspace", "symlink"])
def test_destroy_local_rejects_unowned_files_without_partial_deletion(bootstrap_client, problem):
    import json
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    uid = str(client.app.state.runtime.workspace.uid)
    legacy = path.parent / "catalog.sqlite"
    if problem == "symlink":
        legacy.symlink_to(path)
    else:
        legacy.write_bytes(b"do not delete")
    if problem != "unmarked":
        legacy.with_name(legacy.name + ".metatables-scope.json").write_text(json.dumps({
            "workspace_uid": str(uuid4()) if problem == "foreign_workspace" else uid, "purpose": "catalog"}))
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 409, result.text
    assert path.exists() and legacy.exists()
    assert client.get("/runtime-context/").json()["bootstrap"]["active"]


def test_destroy_local_requires_current_path_confirmation_and_owner(bootstrap_client):
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    assert client.post("/runtime-bootstrap/destroy-local/", json={"path": str(path)}).status_code == 422
    assert client.post("/runtime-bootstrap/destroy-local/", json={"path": str(path), "confirmation": "no"}).status_code == 422
    assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path.parent / "wrong.sqlite")).status_code == 409
    client.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(uuid4())
    try:
        assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path)).status_code == 403
    finally:
        client.app.dependency_overrides.clear()
    assert path.exists()


def test_destroy_local_refuses_hosted_runtime(bootstrap_client):
    from dataclasses import replace
    client, path, _ = bootstrap_client
    state = client.app.state.runtime
    client.app.state.runtime = replace(state, config=RuntimeConfig(local_mode=False))
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    client.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(state.identity.user_uid)
    try:
        assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path)).status_code == 403
    finally:
        client.app.dependency_overrides.clear()
        client.app.state.runtime = state
    assert not path.exists()


def test_destroy_local_waits_for_requests_and_migration_connections(bootstrap_client):
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    control = client.app.state.runtime_control
    control.active = 1
    try:
        assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path)).status_code == 409
    finally:
        control.active = 0
    lease = control.hold_migration(client.app.state.runtime.identity.user_uid, client.app.state.runtime)
    assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path)).status_code == 409
    assert path.exists()
    from uuid import UUID
    control.release_migration(UUID(lease["runtime_lease_uid"]), client.app.state.runtime.identity.user_uid)


def test_destroy_local_refuses_another_process_initialization_lock(bootstrap_client):
    import fcntl
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    with path.with_name(path.name + ".bootstrap.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path)).status_code == 409
    assert path.exists()


def test_destroy_local_refuses_unfinished_catalog_work(bootstrap_client):
    from metatables.api.backend.persistence.models import PhysicalOperation
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    state = client.app.state.runtime
    with state.bootstrap.factory() as session:
        session.add(PhysicalOperation(data_source_uid=state.binding.source_uid,
            operation_kind="create_table", idempotency_key="unfinished-local-work", status="planned"))
        session.commit()
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 409 and "Finish updates" in result.text
    assert path.exists() and state.bootstrap.active


def test_failed_local_destruction_stays_inactive_and_can_be_retried(bootstrap_client, monkeypatch):
    from pathlib import Path
    client, path, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    unlink = Path.unlink
    def fail_target(self, *args, **kwargs):
        if self == path:
            raise PermissionError("synthetic failure")
        return unlink(self, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail_target)
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 409
    assert not client.get("/runtime-context/").json()["bootstrap"]["active"]
    assert client.get("/data-sources/").status_code == 200
    assert path.exists() and path.with_name(path.name + ".metatables-scope.json").exists()
    monkeypatch.setattr(Path, "unlink", unlink)
    result = client.post("/runtime-bootstrap/destroy-local/", json=destroy_body(path))
    assert result.status_code == 200 and result.json()["status"] == "migration_required"
    assert not path.exists()


@pytest.fixture(autouse=True)
def trusted_platform_admin_for_runtime_lifecycle(monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), True))


def test_local_operator_administers_the_runtime_without_platform_admin(bootstrap_client, monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), False))
    client, path, _ = bootstrap_client
    bootstrap = client.get("/runtime-context/").json()["bootstrap"]
    assert bootstrap["can_configure"] is True
    assert bootstrap["candidate"]["configuration"]["path"] == str(path)
    response = client.post("/runtime-bootstrap/migrate/")
    assert response.status_code == 200, response.text
    assert response.json()["active"] is True
    assert client.get("/caller/").json()["is_admin"] is True


def test_the_catalog_pool_holds_serving_concurrency_connections(bootstrap_client):
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    pool = client.app.state.runtime.bootstrap.engine.pool
    # T from configuration.yaml, default 20, with no overflow (ADR 0022).
    assert (pool.size(), pool._max_overflow) == (20, 0)
