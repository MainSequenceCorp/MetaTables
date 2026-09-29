"""Exercise registry ownership, deletion protection and lazy platform Secret resolution."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import create_app
from api.app.runtime import RuntimeConfig
from api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.database import create_catalog_engine, upgrade_catalog
from api.backend.persistence.models import DataSource, MetaTable


@pytest.fixture
def registry(tmp_path):
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    upgrade_catalog(engine)
    user = uuid4()
    factory = sessionmaker(engine, expire_on_commit=False)
    def sessions():
        with factory() as session:
            yield session
    app = create_app(RuntimeConfig.from_environment({}))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, is_admin=True)
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, app=app, user=user, factory=factory)
    engine.dispose()


def registration(**values):
    return dict(display_name="Analytics", class_type="postgresql", configuration={
        "host": "database.example.test", "database_name": "analytics", "database_user": "tables",
        "password_secret_uid": str(uuid4()),
    }, **values)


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
    def secret_lookup(uid):
        calls.append(uid)
        return SimpleNamespace(value=SecretStr(f"password-{len(calls)}"))
    monkeypatch.setattr(Secret, 'get_by_uid', secret_lookup)
    provider = CatalogDataSourceProvider(f.factory)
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
    monkeypatch.setattr('api.app.routes.data_sources.validate_connection', lambda *a: pytest.fail('Opened local storage'))
    assert f.http.post(f'/data-sources/{uid}/validate/').status_code == 409
    assert f.http.get(f'/data-sources/{uid}/').status_code == 409
    assert f.http.patch(f'/data-sources/{uid}/', json={'is_default': True}).status_code == 409
    assert f.http.delete(f'/data-sources/{uid}/').status_code == 409
    provider = CatalogDataSourceProvider(f.factory)
    for operation in (provider.default_uid, lambda: provider.metadata(uid), lambda: provider.get(uid)):
        with pytest.raises(DataSourceIntegrationError, match='hosted_runtime_rejects_local_storage'):
            operation()
    from api.app.routes.table_introspection import data_source_provider
    from api.backend.persistence.models import MetaTableGrant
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
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "direct_migration_connections_disabled"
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
    monkeypatch.setattr(Secret, 'get_by_uid', lambda uid: SimpleNamespace(value=SecretStr('private-value')))
    monkeypatch.setattr('api.app.routes.data_sources.validate_connection', lambda source: observed.append(source))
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
def test_hosted_engines_advertise_table_workflows(registry, engine):
    values = registration(is_default=True)
    values['class_type'] = engine
    response = registry.http.post('/data-sources/', json=values)
    assert response.status_code == 201, response.text
    source = response.json()
    assert {'supports_table_registration', 'supports_compiled_select', 'supports_schema_migrations'} <= set(source['capabilities'])
    assert 'supports_timescale_extension' not in source['capabilities']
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
    monkeypatch.setattr(Secret, 'get_by_uid', lambda uid: SimpleNamespace(value=SecretStr('private-value')))
    source = registry.http.post('/data-sources/', json=registration()).json()
    url = f"/data-sources/{source['uid']}/"
    def failure(source):
        raise RuntimeError('private-value in driver diagnostic')
    monkeypatch.setattr('api.app.routes.data_sources.validate_connection', failure)
    response = registry.http.post(url + 'validate/')
    assert response.status_code == 503 and 'private-value' not in response.text
    assert registry.http.get(url).json()['status'] == 'FAILED'
    monkeypatch.setattr('api.app.routes.data_sources.validate_connection', lambda source: None)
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

    monkeypatch.setenv("METATABLES_API_URL", 'https://registry.test')
    monkeypatch.setattr(ClientSource, 'build_session', classmethod(lambda cls: object()))
    monkeypatch.setattr(base, 'make_request', request)
    monkeypatch.setattr(models, 'make_request', request)
    values = json.loads((Path(__file__).resolve().parents[2] / 'examples/data_sources' / f'{example}.json').read_text())
    source = ClientSource.register(**values)
    assert ClientSource.get_by_uid(source.uid).display_name == values['display_name']
    assert [s.uid for s in ClientSource.filter(search='Analytics')] == [source.uid]
    updated = source.configure(display_name='Renamed')
    assert updated.display_name == 'Renamed'
    updated.delete()
    assert ClientSource.filter(search='Renamed') == []


def test_unresolved_operations_block_source_deletion(registry):
    from uuid import UUID

    from api.backend.persistence.models import PhysicalOperation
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
