"""Exercise registry ownership, deletion protection and lazy platform Secret resolution."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.routes.data_sources import registration_session
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider
from metatables.api.backend.integrations.credential_store import SDKCredentialStore
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from metatables.api.backend.persistence.models import DataSource, MetaTable


@pytest.fixture
def registry(tmp_path):
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    upgrade_catalog(engine)
    user = uuid4()
    factory = sessionmaker(engine, expire_on_commit=False)
    def sessions():
        with factory() as session:
            yield session
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: false\n")
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=configuration))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[registration_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=True)
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, app=app, user=user, factory=factory)
    engine.dispose()


def registration(**values):
    return dict(display_name="Analytics", class_type="postgresql", configuration={
        "host": "database.example.test", "database_name": "analytics", "database_user": "tables",
        "password_secret_uid": str(uuid4()),
    }, **values)


@pytest.mark.parametrize("engine", ["postgresql", "timescale_db", "mysql", "mssql"])
def test_draft_connection_uses_entered_password_without_saving(registry, monkeypatch, engine):
    from mainsequence.client import Secret
    observed = []
    monkeypatch.setattr(Secret, "create", lambda **kwargs: pytest.fail("Draft test must not create a Secret"))
    monkeypatch.setattr(Secret, "get_by_uid", lambda *args, **kwargs: pytest.fail("Entered password must override its saved reference"))
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", lambda source: observed.append(source))
    body = registration(password="  transient-password  ", storage_access_mode="disabled")
    body["class_type"] = engine
    response = registry.http.post("/data-sources/test-connection/", json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "message": "Connection succeeded."}
    assert observed[0].class_type == engine
    assert observed[0].connection.password == body["password"]
    assert observed[0].storage_access_mode == "read_only"
    assert "transient-password" not in response.text
    assert registry.http.get("/data-sources/").json()["count"] == 0


def test_draft_connection_failure_is_safe_and_does_not_register_source(registry, monkeypatch):
    def fail(source):
        raise RuntimeError("private-password in driver diagnostic")
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", fail)
    response = registry.http.post("/data-sources/test-connection/", json=registration(password="private-password"))
    assert response.status_code == 503
    assert "Connection failed" in response.text and "private-password" not in response.text
    assert registry.http.get("/data-sources/").json()["count"] == 0


def test_draft_connection_does_not_require_an_initialized_catalog(registry, monkeypatch):
    def unavailable():
        pytest.fail("Draft connection test must not open the catalog")
    registry.app.dependency_overrides[catalog_session] = unavailable
    registry.app.dependency_overrides[registration_session] = unavailable
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", lambda source: None)
    assert registry.http.post("/data-sources/test-connection/", json=registration(password="transient")).status_code == 200


def test_draft_connection_is_admin_only_and_validation_does_not_echo_password(registry, monkeypatch):
    monkeypatch.setattr("metatables.api.app.routes.data_sources.validate_connection", lambda source: pytest.fail("Opened a rejected connection"))
    body = registration(password="private-password")
    body["configuration"]["port"] = "private-password"
    response = registry.http.post("/data-sources/test-connection/", json=body)
    assert response.status_code == 422 and "private-password" not in response.text
    registry.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4())
    assert registry.http.post("/data-sources/test-connection/", json=registration(password="private-password")).status_code == 403


@pytest.mark.parametrize("engine", ["postgresql", "timescale_db", "mysql", "mssql"])
def test_password_is_saved_as_secret_and_only_uid_is_registered(registry, monkeypatch, engine):
    from mainsequence.client import Secret
    calls = []
    secret_uid = uuid4()
    def create_secret(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(uid=str(secret_uid), delete=lambda **kw: pytest.fail("Deleted a saved Secret"))
    monkeypatch.setattr(Secret, "create", create_secret)
    body = registration(password="  user-entered-password  ")
    body["class_type"] = engine
    body["configuration"].pop("password_secret_uid")
    response = registry.http.post("/data-sources/", json=body)
    assert response.status_code == 201, response.text
    source = response.json()
    assert len(calls) == 1
    assert calls[0]["value"] == body["password"]
    assert source["configuration"]["password_secret_uid"] == str(secret_uid)
    assert "user-entered-password" not in response.text
    assert "password" not in source
    with registry.factory() as session:
        row = session.get(DataSource, UUID(source["uid"]))
        assert row.configuration["password_secret_uid"] == str(secret_uid)
        assert "user-entered-password" not in str(row.configuration)
    assert "user-entered-password" not in registry.http.get("/data-sources/").text


def test_password_rotation_and_omitted_password_preserve_secret_relationship(registry, monkeypatch):
    from mainsequence.client import Secret
    calls, secret_uid = [], uuid4()
    monkeypatch.setattr(Secret, "create", lambda **kwargs: (calls.append(kwargs) or SimpleNamespace(uid=str(secret_uid))))
    original = registry.http.post("/data-sources/", json=registration()).json()
    url = f"/data-sources/{original['uid']}/"
    edited = registry.http.patch(url, json={"display_name": "Renamed"}).json()
    assert not calls
    assert edited["configuration"]["password_secret_uid"] == original["configuration"]["password_secret_uid"]
    rotated = registry.http.patch(url, json={"password": "new-password"})
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["configuration"]["password_secret_uid"] == str(secret_uid)
    assert calls[0]["value"] == "new-password"
    assert "new-password" not in rotated.text


def test_password_secret_failure_is_safe_and_registration_does_not_proceed(registry, monkeypatch):
    from mainsequence.client import Secret
    def fail(**kwargs):
        raise RuntimeError("driver diagnostic includes user-entered-password")
    monkeypatch.setattr(Secret, "create", fail)
    response = registry.http.post("/data-sources/", json=registration(password="user-entered-password"))
    assert response.status_code == 503
    assert "user-entered-password" not in response.text
    assert registry.http.get("/data-sources/").json()["count"] == 0


def test_password_validation_and_admin_admission_precede_secret_creation(registry, monkeypatch):
    from mainsequence.client import Secret
    monkeypatch.setattr(Secret, "create", lambda **kw: pytest.fail("Created Secret for rejected request"))
    assert registry.http.post("/data-sources/", json=registration(password="")).status_code == 422
    values = registration(password="must-not-echo")
    values["configuration"]["port"] = 70000
    response = registry.http.post("/data-sources/", json=values)
    assert response.status_code == 422 and "must-not-echo" not in response.text
    registry.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4())
    assert registry.http.post("/data-sources/", json=registration(password="must-not-echo")).status_code == 403


def test_catalog_datasource_is_selectable_and_listed_once(registry):
    from metatables.api.app.bootstrap import registered_hosted_source
    f = registry
    created = f.http.post('/data-sources/', json=registration())
    uid = created.json()['uid']
    # The actual catalog is already active; Settings must resolve this source
    # without requiring another registration in private bootstrap storage.
    bootstrap = f.app.state.runtime.bootstrap
    bootstrap.active, bootstrap.factory = True, f.factory
    request = SimpleNamespace(app=f.app)
    assert registered_hosted_source(request, UUID(uid))['display_name'] == 'Analytics'
    assert f.http.get('/data-sources/').json()['count'] == 1
    assert f.http.get(f'/data-sources/{uid}/').json()['uid'] == uid


def test_registry_crud_secret_rotation_and_default_protection(registry, monkeypatch):
    from mainsequence.client import Secret
    f = registry
    values = registration(is_default=True)
    response = f.http.post('/data-sources/', json=values)
    assert response.status_code == 201, response.text
    source = response.json()
    uid = source['uid']
    assert source['can_manage'] and source['is_default']
    calls = []
    def secret_lookup(uid, **kwargs):
        calls.append(uid)
        return SimpleNamespace(value=SecretStr(f"password-{len(calls)}"))
    monkeypatch.setattr(Secret, 'get_by_uid', secret_lookup)
    provider = CatalogDataSourceProvider(f.factory, SDKCredentialStore())
    assert str(provider.default_uid()) == uid
    assert provider.metadata(provider.default_uid()).display_name == 'Analytics'
    assert not calls
    assert provider.get(provider.default_uid()).connection.password == 'password-1'
    assert provider.get(provider.default_uid()).connection.password == 'password-2'
    assert 'password-2' not in f.http.get(f'/data-sources/{uid}/').text
    assert f.http.delete(f'/data-sources/{uid}/').status_code == 409
    response = f.http.patch(f'/data-sources/{uid}/', json={'storage_access_mode': 'disabled'})
    assert response.status_code == 200
    with pytest.raises(DataSourceIntegrationError, match='disabled'):
        provider.get(provider.default_uid())
    assert len(calls) == 2
    assert f.http.patch(f'/data-sources/{uid}/', json={'is_default': False}).status_code == 200
    assert f.http.delete(f'/data-sources/{uid}/').status_code == 204
    assert len(calls) == 2


def test_management_is_admin_only_and_no_plaintext_configuration(registry):
    f = registry
    values = registration()
    values['configuration']['password'] = 'do-not-store'
    rejected = f.http.post('/data-sources/', json=values)
    assert rejected.status_code == 422
    assert 'do-not-store' not in rejected.text
    response = f.http.post('/data-sources/', json=registration())
    uid = response.json()['uid']
    f.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4())
    result = f.http.get(f'/data-sources/{uid}/').json()
    assert result['configuration'] is None and not result['can_manage']
    listing = f.http.get('/data-sources/')
    assert listing.status_code == 200
    listed = next(row for row in listing.json()['results'] if row['uid'] == uid)
    assert listed['configuration'] is None and not listed['can_manage']
    assert f.http.get(f'/data-sources/{uid}/summary/').status_code == 200
    for path in ('/runtime-bootstrap/select/', '/runtime-bootstrap/hosted/select/'):
        assert f.http.post(path, json={'source_uid': uid}).status_code == 403
    assert f.http.patch(f'/data-sources/{uid}/', json={'display_name': 'stolen'}).status_code == 403
    assert f.http.delete(f'/data-sources/{uid}/').status_code == 403
    # Creator identity does not grant access after admin rights are removed.
    f.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=f.user)
    assert f.http.get(f'/data-sources/{uid}/').json()['configuration'] is None
    assert f.http.get(f'/data-sources/{uid}/summary/').json()['highlight_fields'] == []
    f.app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=uuid4(), is_admin=True)
    assert f.http.get(f'/data-sources/{uid}/').json()['configuration'] is not None
    assert {field['key'] for field in f.http.get(f'/data-sources/{uid}/summary/').json()['highlight_fields']} >= {'host', 'database_name'}


def test_hosted_registry_rejects_injected_sqlite_before_connection_or_secrets(registry, tmp_path, monkeypatch):
    from mainsequence.client import Secret
    f = registry
    uid = uuid4()
    import sqlite3
    sqlite3.connect(tmp_path / "tables.sqlite").close()
    with f.factory() as session:
        session.add(DataSource(uid=uid, created_by_user_uid=f.user, display_name='Local', class_type='sqlite',
            configuration={'path': str(tmp_path / 'tables.sqlite')}, storage_access_mode='read_write',
            status='AVAILABLE', is_default=True))
        session.commit()
    monkeypatch.setattr(Secret, 'get_by_uid', lambda *a: pytest.fail('SQLite requested a Secret'))
    monkeypatch.setattr('metatables.api.app.routes.data_sources.validate_connection', lambda *a: pytest.fail('Opened local storage'))
    assert f.http.post(f'/data-sources/{uid}/validate/').status_code == 409
    assert f.http.get(f'/data-sources/{uid}/').status_code == 409
    assert f.http.patch(f'/data-sources/{uid}/', json={'is_default': True}).status_code == 409
    assert f.http.delete(f'/data-sources/{uid}/').status_code == 409
    provider = CatalogDataSourceProvider(f.factory, SDKCredentialStore())
    for operation in (provider.default_uid, lambda: provider.metadata(uid), lambda: provider.get(uid)):
        with pytest.raises(DataSourceIntegrationError, match='hosted_runtime_rejects_local_storage'):
            operation()
    from metatables.api.app.routes.table_introspection import data_source_provider
    from metatables.api.backend.persistence.models import MetaTableGrant
    table_uid = uuid4()
    with f.factory() as session:
        session.add(MetaTable(uid=table_uid, data_source_uid=uid, kind='relational',
            physical_table_name='managed', management_mode='platform_managed',
            schema_management_mode='alembic_managed', provisioning_status='reserved', protect_from_deletion=True))
        session.flush()
        session.add(MetaTableGrant(meta_table_uid=table_uid, principal_kind='user', principal_uid=f.user,
                                  access_level="writer"))
        session.commit()
    # This hosted fixture uses SQLite: its source reader must not take the
    # catalog writer's BEGIN IMMEDIATE lock while the HTTP request holds it.
    from sqlalchemy import create_engine
    reader = create_engine(f.factory.kw['bind'].url)
    try:
        f.app.dependency_overrides[data_source_provider] = lambda: CatalogDataSourceProvider(sessionmaker(reader))
        response = f.http.post(f'/meta-tables/{table_uid}/migration-connection/', json={})
        assert response.status_code == 503
        assert response.json()["detail"] == "DataSource is unavailable."
        assert 'uri' not in response.json()
    finally:
        reader.dispose()


def test_unknown_engines_are_rejected(registry):
    for engine in ('duck_db', 'unknown', 'sqlite'):
        values = registration()
        values['class_type'] = engine
        assert registry.http.post('/data-sources/', json=values).status_code == 422


@pytest.mark.parametrize('engine,port,schema', [('postgresql', 5432, 'public'), ('timescale_db', 5432, 'public'), ('mysql', 3306, 'analytics'), ('mssql', 1433, 'dbo')])
def test_engine_management_and_validation(registry, monkeypatch, engine, port, schema):
    from mainsequence.client import Secret
    values = registration()
    values['class_type'] = engine
    response = registry.http.post('/data-sources/', json=values)
    assert response.status_code == 201, response.text
    source = response.json()
    uid = source['uid']
    assert source['configuration']['port'] == port
    assert source['configuration']['default_schema'] == schema
    observed = []
    monkeypatch.setattr(Secret, 'get_by_uid', lambda uid, **kwargs: SimpleNamespace(value=SecretStr('private-value')))
    monkeypatch.setattr('metatables.api.app.routes.data_sources.validate_connection', lambda source: observed.append(source))
    assert registry.http.post(f'/data-sources/{uid}/validate/').status_code == 200
    assert observed[0].class_type == engine
    assert observed[0].connection.password == 'private-value'
    assert observed[0].connection.port == port
    assert 'private-value' not in registry.http.get('/data-sources/').text
    config = source['configuration'] | {'host': 'new.example.test'}
    response = registry.http.patch(f'/data-sources/{uid}/', json={'configuration': config, 'display_name': 'Renamed'})
    assert response.status_code == 200, response.text
    assert response.json()['configuration']['host'] == 'new.example.test'
    assert registry.http.delete(f'/data-sources/{uid}/').status_code == 204


@pytest.mark.parametrize('engine', ['mysql', 'mssql'])
def test_hosted_engines_register_without_static_feature_flags(registry, engine):
    values = registration(is_default=True)
    values['class_type'] = engine
    response = registry.http.post('/data-sources/', json=values)
    assert response.status_code == 201, response.text
    source = response.json()
    assert source['class_type'] == engine
    assert 'capabilities' not in source
    summary = registry.http.get(f"/data-sources/{source['uid']}/summary/").json()
    assert 'table_workflows_supported' not in summary['extensions']
    assert registry.http.patch(f"/data-sources/{source['uid']}/", json={'is_default': False}).status_code == 200
    assert registry.http.patch(f"/data-sources/{source['uid']}/", json={'is_default': True}).status_code == 200


@pytest.mark.parametrize('engine,invalid', [
    ('mssql', {'ssl_mode': 'require'}), ('mysql', {'encrypt': True}),
    ('mysql', {'default_schema': 'another_database'}), ('mysql', {'ssl_mode': 'prefer'}),
])
def test_configuration_must_match_its_engine_on_create_and_edit(registry, engine, invalid):
    values = registration()
    values['class_type'] = engine
    config = values['configuration'] | invalid
    assert registry.http.post('/data-sources/', json=values | {'configuration': config}).status_code == 422
    source = registry.http.post('/data-sources/', json=values).json()
    response = registry.http.patch(f"/data-sources/{source['uid']}/", json={'configuration': config})
    assert response.status_code == 422, response.text


def test_validation_failure_is_secret_safe_and_can_recover(registry, monkeypatch):
    from mainsequence.client import Secret
    monkeypatch.setattr(Secret, 'get_by_uid', lambda uid, **kwargs: SimpleNamespace(value=SecretStr('private-value')))
    source = registry.http.post('/data-sources/', json=registration()).json()
    url = f"/data-sources/{source['uid']}/"
    def failure(source):
        raise RuntimeError('private-value in driver diagnostic')
    monkeypatch.setattr('metatables.api.app.routes.data_sources.validate_connection', failure)
    response = registry.http.post(url + 'validate/')
    assert response.status_code == 503 and 'private-value' not in response.text
    assert registry.http.get(url).json()['status'] == 'FAILED'
    monkeypatch.setattr('metatables.api.app.routes.data_sources.validate_connection', lambda source: None)
    assert registry.http.post(url + 'validate/').json()['status'] == 'AVAILABLE'


@pytest.mark.parametrize('example', ['postgresql', 'mysql', 'mssql'])
def test_python_client_uses_registry_http_contract(registry, monkeypatch, example):
    import json
    from pathlib import Path
    from urllib.parse import urlsplit

    from mainsequence.client import base

    from metatables import DataSource as ClientSource
    from metatables import models

    def request(*, r_type, url, payload=None, **kwargs):
        return registry.http.request(r_type, urlsplit(url).path, **(payload or {}))

    monkeypatch.setenv("METATABLES_API_URL", 'http://127.0.0.1:18500')
    monkeypatch.setattr(ClientSource, 'build_session', classmethod(lambda cls: object()))
    monkeypatch.setattr(base, 'make_request', request)
    monkeypatch.setattr(models, 'make_request', request)
    values = json.loads((Path(__file__).resolve().parents[2] / 'src/metatables/examples/data_sources' / f'{example}.json').read_text())
    source = ClientSource.register(**values)
    assert ClientSource.get_by_uid(source.uid).display_name == values['display_name']
    assert [s.uid for s in ClientSource.filter(search='Analytics')] == [source.uid]
    updated = source.configure(display_name='Renamed')
    assert updated.display_name == 'Renamed'
    updated.delete()
    assert ClientSource.filter(search='Renamed') == []


def test_unresolved_operations_block_source_deletion(registry):
    from uuid import UUID

    from metatables.api.backend.persistence.models import PhysicalOperation
    uid = registry.http.post('/data-sources/', json=registration()).json()['uid']
    with registry.factory() as session:
        operation = PhysicalOperation(data_source_uid=UUID(uid), operation_kind='create_table',
            idempotency_key='test',
            status='reconciliation_required')
        session.add(operation)
        session.commit()
    assert registry.http.delete(f'/data-sources/{uid}/').status_code == 409
    with registry.factory() as session:
        operation = session.scalar(select(PhysicalOperation))
        operation.status = 'applied'
        session.commit()
    assert registry.http.delete(f'/data-sources/{uid}/').status_code == 204
