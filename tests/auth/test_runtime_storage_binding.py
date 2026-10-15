"""The real local API cannot combine a workspace catalog with other storage."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from metatables.api.app.main import create_app
from metatables.api.app.runtime import LocalIdentity, RuntimeConfig, initialize_runtime
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.api.backend.integrations.runtime_binding import RuntimeBindingError
from metatables.api.backend.persistence.database import create_catalog_engine
from metatables.api.backend.persistence.models import DataSource, MetaTable, MetaTableGrant


@pytest.fixture
def local(monkeypatch, tmp_path, stub_git_source):
    monkeypatch.delenv('METATABLES_CATALOG_DATABASE_URL', raising=False)
    workspace = select_local_workspace(source=stub_git_source,
        values={'METATABLES_LOCAL_STORAGE_DIR': str(tmp_path / 'storage')})
    identity = LocalIdentity(uuid4(), workspace)
    monkeypatch.setattr('metatables.api.app.runtime.resolve_sdk_identity', lambda: identity)
    monkeypatch.setattr('metatables.api.app.runtime.validate_local_listener', lambda config: None)
    configuration = tmp_path / 'configuration.yaml'
    configuration.write_text('local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n')
    config = RuntimeConfig(configuration_path=configuration, local_mode=True, bind_host='127.0.0.1', bind_port=18473,
                           listener_fd=9, local_token='t' * 48)
    app = create_app(config)
    engine = create_catalog_engine(workspace.catalog_url, allow_sqlite=True)
    try:
        with TestClient(app, base_url='http://127.0.0.1:18473', client=('127.0.0.1', 52000),
                        headers={'X-MetaTables-Local-Token': 't' * 48}) as client:
            response = client.post("/runtime-bootstrap/migrate/")
            assert response.status_code == 200, response.text
            yield SimpleNamespace(client=client, app=app, workspace=workspace, identity=identity,
                                  config=config, factory=sessionmaker(engine, expire_on_commit=False))
    finally:
        engine.dispose()


@pytest.mark.parametrize('engine', ['postgresql', 'timescale_db', 'mysql', 'mssql'])
def test_local_cannot_register_remote_default(local, engine):
    response = local.client.post('/data-sources/', json={
        'display_name': 'Remote', 'class_type': engine, 'is_default': True,
        'configuration': {'host': 'never-connect.invalid', 'database_name': 'db', 'database_user': 'user'},
    })
    assert response.status_code == 409, response.text
    rows = local.client.get('/data-sources/').json()['results']
    assert len(rows) == 1 and rows[0]['class_type'] == 'sqlite'
    assert rows[0]['is_default'] and not rows[0]['can_manage']
    context = local.client.get('/runtime-context/').json()
    assert context['local_mode'] and context['dialect'] == 'sqlite'
    assert context['data_source']['uid'] == str(local.workspace.data_source.uid)


@pytest.mark.parametrize('method,suffix,body', [
    ('PATCH', '', {'is_default': False}),
    ('PATCH', '', {'storage_access_mode': 'disabled'}),
    ('PATCH', '', {'configuration': {'path': '/tmp/other.sqlite'}}),
    ('DELETE', '', None),
    ('POST', 'validate/', None),
])
def test_local_source_is_read_only_through_management_api(local, method, suffix, body):
    uid = local.workspace.data_source.uid
    response = local.client.request(method, f'/data-sources/{uid}/{suffix}', json=body)
    assert response.status_code == 409, response.text
    with local.factory() as session:
        row = session.get(DataSource, uid)
        assert row.is_default and row.storage_access_mode == 'read_write' and row.status == 'AVAILABLE'


@pytest.mark.parametrize('mutation', ['path', 'default', 'engine', 'extra_source', 'foreign_table'])
def test_local_startup_rejects_catalog_drift(local, mutation, tmp_path):
    with local.factory() as session:
        row = session.get(DataSource, local.workspace.data_source.uid)
        if mutation == 'path':
            row.configuration = {'path': str(tmp_path / 'different.sqlite')}
        elif mutation == 'default':
            row.is_default = False
        elif mutation == 'engine':
            row.class_type = 'postgresql'
        elif mutation == 'extra_source':
            session.add(DataSource(created_by_user_uid=local.identity.user_uid, display_name='Other',
                class_type='postgresql', configuration={}, is_default=False))
        else:
            session.add(MetaTable(data_source_uid=uuid4(), kind='relational', physical_table_name='other',
                management_mode='external_registered', schema_management_mode='external_registered',
                provisioning_status='active'))
        session.commit()
    state = initialize_runtime(local.config)
    assert state.bootstrap.status in {"incompatible", "unavailable"}
    assert not state.bootstrap.active


def test_local_explicit_foreign_uid_and_migration_fail_before_secrets(local, monkeypatch):
    from mainsequence.client import Secret
    monkeypatch.setattr(Secret, 'get_by_uid', lambda *a: pytest.fail('Resolved a remote Secret'))
    foreign_uid, table_uid = uuid4(), uuid4()
    with local.factory() as session:
        session.add(DataSource(uid=foreign_uid, created_by_user_uid=local.identity.user_uid,
            display_name='Injected remote source', class_type='postgresql', is_default=False,
            configuration={'host': 'never-connect.invalid', 'database_name': 'db',
                           'database_user': 'user', 'password_secret_uid': str(uuid4())}))
        session.add(MetaTable(uid=table_uid, data_source_uid=foreign_uid, kind='relational',
            physical_table_name='injected', management_mode='platform_managed',
            schema_management_mode='alembic_managed', provisioning_status='reserved',
            protect_from_deletion=True))
        session.flush()
        session.add(MetaTableGrant(meta_table_uid=table_uid, principal_kind='user',
            principal_uid=local.identity.user_uid, access_level="writer"))
        session.commit()
    provider = local.app.state.runtime.data_sources
    with pytest.raises(RuntimeBindingError):
        provider.get(foreign_uid)
    assert provider.metadata(foreign_uid).uid == foreign_uid
    response = local.client.post(f'/meta-tables/{table_uid}/migration-connection/', json={})
    assert response.status_code == 503
    assert response.json()["detail"] == "DataSource is unavailable."
    assert 'uri' not in response.json()


def test_valid_local_restart_checks_schema_without_migrating(local):
    restarted = initialize_runtime(local.config)
    assert restarted.bootstrap.status == "ready"
    assert restarted.bootstrap.uid == local.workspace.data_source.uid
    assert restarted.bootstrap.workspace.tables_path == local.workspace.tables_path


@pytest.mark.parametrize("operation", ["query", "select", "insert", "update", "delete", "upsert"])
def test_external_sql_target_reports_policy_conflict_before_credentials(local, monkeypatch, operation):
    from mainsequence.client import Secret

    monkeypatch.setattr(Secret, "get_by_uid", lambda *a, **kw: pytest.fail("Resolved an external Secret"))
    uid = uuid4()
    with local.factory() as session:
        session.add(DataSource(uid=uid, created_by_user_uid=local.identity.user_uid,
            display_name="External reader", class_type="postgresql", is_default=False,
            storage_access_mode="read_only", configuration={"host": "never-connect.invalid",
                "database_name": "db", "database_user": "reader", "password_secret_uid": str(uuid4())}))
        session.commit()
    if operation == "query":
        response = local.client.post("/meta-tables/run-query/", json={"data_source_uid": str(uid), "sql": "SELECT 1"})
    else:
        response = local.client.post("/meta-tables/execute-operation/", json={
            "data_source_uid": str(uid), "operation": operation, "statement": {"sql": "SELECT 1"}})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "data_source_not_selected_runtime"
    assert "read_rows()" in response.json()["detail"]["detail"]
    assert local.app.state.runtime.binding.source_uid == local.workspace.data_source.uid


def test_missing_hosted_catalog_cannot_be_selected_after_startup(monkeypatch):
    from fastapi import HTTPException

    from metatables.api.app.auth.local_actor import catalog_session_factory
    from metatables.api.app.runtime import data_source_provider
    monkeypatch.delenv('METATABLES_CATALOG_DATABASE_URL', raising=False)
    state = initialize_runtime(RuntimeConfig(local_mode=False))
    monkeypatch.setenv('METATABLES_CATALOG_DATABASE_URL', 'postgresql://fixture/late')
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=state)))
    with pytest.raises(HTTPException) as error:
        catalog_session_factory(request)
    assert error.value.status_code == 503
    with pytest.raises(RuntimeBindingError):
        data_source_provider(state)


@pytest.fixture(autouse=True)
def trusted_platform_admin_for_runtime_lifecycle(monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), True))


def test_database_permission_status_reads_state_without_repair_or_secrets(local, monkeypatch):
    from mainsequence.client import Secret

    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    from metatables.api.backend.persistence.models import SQLSecurityState
    monkeypatch.setattr(SQLiteAccess, "initialize", lambda *args: pytest.fail("Reading status must not repair"))
    monkeypatch.setattr(Secret, "get_by_uid", lambda *args: pytest.fail("Reading status must not resolve Secrets"))
    response = local.client.get("/security/database-permissions/")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "ready" and data["sql_enabled"]
    assert not data["synchronization_pending"]
    assert data["enforcement"] == "sqlite_authorizer"
    assert data["data_source_uid"] == str(local.workspace.data_source.uid)
    assert data["active_tables"] == data["covered_tables"] == 0
    assert data["tables"] == []
    with local.factory() as session:
        assert session.get(SQLSecurityState, 1).ready


@pytest.mark.parametrize("ready,pending,status", [(False, False, "repair_required"), (True, True, "pending")])
def test_database_permission_status_reports_paused_and_pending_states(local, ready, pending, status):
    from metatables.api.backend.persistence.models import SQLSecurityState
    with local.factory() as session:
        state = session.get(SQLSecurityState, 1)
        state.ready, state.pending = ready, pending
        session.commit()
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == status
    assert data["sql_enabled"] is ready
    assert data["synchronization_pending"] is pending
    with local.factory() as session:
        state = session.get(SQLSecurityState, 1)
        assert state.ready is ready and state.pending is pending


def test_database_permission_status_identifies_missing_table_policies(local):
    from metatables.api.backend.persistence.models import SQLTablePolicy
    with local.factory() as session:
        checked = MetaTable(data_source_uid=local.workspace.data_source.uid, kind="relational",
            physical_table_name="checked", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active")
        missing = MetaTable(data_source_uid=local.workspace.data_source.uid, kind="relational",
            physical_table_name="missing", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active")
        session.add_all([checked, missing]); session.flush()
        session.add(SQLTablePolicy(table_uid=checked.uid, schema_name="main", table_name="checked", writable=False))
        session.commit()
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == "repair_required"
    assert data["active_tables"] == 2 and data["covered_tables"] == data["missing_policies"] == 1
    assert [(row["name"], row["policy_present"], row["writes_supported"]) for row in data["tables"]] == [
        ("checked", True, False), ("missing", False, False)]


def test_failed_security_check_is_recorded_and_never_pauses_sql(local, monkeypatch):
    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("private diagnostic")
        patch.setattr(SQLiteAccess, "initialize", fail)
        response = local.client.post("/security/checks/")
        assert response.status_code == 503 and "private diagnostic" not in response.text
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == "ready" and data["sql_enabled"]
    assert data["last_check"]["outcome"] == "failed" and data["last_check"]["error"] == "RuntimeError"
    response = local.client.post("/security/checks/")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "finished"
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == "ready" and data["sql_enabled"]
    assert data["last_check"] == response.json()["last_check"]
    assert data["last_check"]["outcome"] == "passed" and data["last_check"]["trigger"] == "admin"


def test_missing_database_permission_state_is_restored_by_the_security_check(local):
    from metatables.api.backend.persistence.models import SQLSecurityState
    with local.factory() as session:
        session.delete(session.get(SQLSecurityState, 1)); session.commit()
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == "repair_required" and not data["sql_enabled"] and data["last_check"] is None
    assert local.client.post("/security/checks/").status_code == 200
    data = local.client.get("/security/database-permissions/").json()
    assert data["status"] == "ready" and data["last_check"]["outcome"] == "passed"


def test_security_check_is_admin_only(local):
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    local.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4())
    assert local.client.post("/security/checks/").status_code == 403


def test_database_permission_state_is_admin_only(local):
    from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
    local.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4())
    assert local.client.get("/security/database-permissions/").status_code == 403


@pytest.mark.parametrize("engine", ["postgresql", "timescale_db", "mysql", "mssql"])
@pytest.mark.parametrize("permission_state", ["ready", "paused", "missing"])
def test_external_source_management_does_not_reconcile_runtime_permissions(
    local, monkeypatch, engine, permission_state
):
    from uuid import UUID

    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    from metatables.api.backend.persistence.models import Credential, SQLSecurityState

    with local.factory() as session:
        state = session.get(SQLSecurityState, 1)
        if permission_state == "missing":
            session.delete(state)
        elif permission_state == "paused":
            state.ready = False
        session.commit()
    reconciliations = []
    original = SQLiteAccess.reconcile

    def reconcile(self, session, **kwargs):
        reconciliations.append(True)
        return original(self, session, **kwargs)

    monkeypatch.setattr(SQLiteAccess, "reconcile", reconcile)
    validated = []
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", validated.append)
    response = local.client.post("/data-sources/", json={
        "display_name": "Read-only external source", "class_type": engine,
        "storage_access_mode": "read_only", "password": "local-test-password",
        "configuration": {
            "host": "never-connect.invalid", "database_name": "analytics",
            "database_user": "reader",
        },
    })
    assert response.status_code == 201, response.text
    assert "local-test-password" not in response.text
    source = response.json()
    uid = UUID(source["uid"])
    credential_uid = UUID(source["configuration"]["password_secret_uid"])
    with local.factory() as session:
        assert session.get(DataSource, uid).storage_access_mode == "read_only"
        assert session.get(Credential, credential_uid) is not None
    assert local.app.state.runtime.credential_store.resolve(
        credential_uid, "database_password"
    ) == "local-test-password"
    url = f"/data-sources/{uid}/"
    assert local.client.patch(url, json={"display_name": "Renamed"}).status_code == 200
    assert local.client.post(url + "validate/").status_code == 200
    assert validated[0].connection.password == "local-test-password"
    assert local.client.delete(url).status_code == 204
    assert not reconciliations
    with local.factory() as session:
        state = session.get(SQLSecurityState, 1)
        if permission_state == "missing":
            assert state is None
        else:
            assert state.ready is (permission_state == "ready")
    if permission_state != "ready":
        result = local.client.post("/meta-tables/run-query/", json={
            "data_source_uid": str(local.workspace.data_source.uid), "sql": "SELECT 1",
        })
        assert result.status_code == 503
        assert result.json()["detail"]["code"] == "sql_security_not_initialized"
