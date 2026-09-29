"""Runtime initialization remains readable before a DataSource is configured."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.app import runtime
from api.app.auth import boundary, local_actor
from api.app.main import create_app
from api.backend.integrations.catalog_data_sources import CatalogDataSourceProvider
from api.backend.persistence.models import Base


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    from mainsequence.client.models_user import OrganizationEnvironment

    user, environment = uuid4(), uuid4()
    monkeypatch.setattr(boundary, 'configured_verifier', lambda: SimpleNamespace(verify=lambda assertion: SimpleNamespace(user_uid=str(user), environment_uid=str(environment))))
    calls = []
    def lookup(cls, uid, timeout=None):
        calls.append(uid)
        assert uid == str(environment)
        return SimpleNamespace(uid=uid, name='Development', is_production=False, required_repository_branch='develop')
    monkeypatch.setattr(OrganizationEnvironment, 'get_by_uid', classmethod(lookup))
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: false\n")
    app = create_app(runtime.RuntimeConfig(local_mode=False, configuration_path=configuration))
    with TestClient(app, base_url='https://metatables.example.test', headers={'X-MainSequence-Caller-Assertion': 'verified'}) as client:
        yield SimpleNamespace(client=client, user=user, environment=environment, calls=calls)


def test_empty_hosted_scaffold_returns_null_setting_and_verified_environment(hosted):
    response = hosted.client.get('/runtime-context/')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    data = response.json()
    assert data['local_mode'] is False
    assert data['api_endpoint'] == 'https://metatables.example.test'
    assert data['data_source'] is None
    assert data['dialect'] is None and data['default_schema'] is None
    assert data['capabilities'] == []
    assert data['data_source_error'] == 'runtime_not_initialized'
    assert data['data_source_selection'] == 'runtime_binding'
    assert data['hosted_environment']['uid'] == str(hosted.environment)
    assert data['hosted_environment']['status'] == 'verified'
    assert data['hosted_environment']['name'] == 'Development'
    assert hosted.calls == [str(hosted.environment)]
    hosted.client.app.state.runtime_control.error = "A current runtime error"
    refreshed = hosted.client.get('/runtime-context/').json()
    assert refreshed['runtime_switch_error'] == "A current runtime error"
    assert hosted.calls == [str(hosted.environment)]  # Metadata is cached; runtime state is live.


def test_settings_are_available_but_catalog_routes_wait_for_bootstrap(hosted):
    assert hosted.client.get('/runtime-context/').status_code == 200
    assert hosted.client.get('/data-sources/').status_code == 503
    assert hosted.client.post('/runtime-bootstrap/activate/').status_code == 409


def test_admin_can_register_runtime_datasource_before_hosted_catalog_exists(hosted):
    body = {'display_name': 'Primary hosted database', 'class_type': 'postgresql', 'configuration': {
        'host': 'db.example.invalid', 'port': 5432, 'database_name': 'metatables',
        'database_user': 'metatables', 'ssl_mode': 'disable'}}
    created = hosted.client.post('/runtime-source-candidates/', json=body)
    assert created.status_code == 201, created.text
    source = created.json()
    assert source['display_name'] == 'Primary hosted database'
    assert source['status'] == 'REGISTERED'
    listed = hosted.client.get('/runtime-source-candidates/')
    assert listed.status_code == 200
    assert [row['uid'] for row in listed.json()['results']] == [source['uid']]
    assert hosted.client.get(f"/runtime-source-candidates/{source['uid']}/summary/").status_code == 200
    assert hosted.client.get('/runtime-context/').json()['bootstrap']['status'] == 'unconfigured'


def test_registered_runtime_datasource_can_be_edited_and_removed_before_selection(hosted):
    body = {'display_name': 'First connection', 'class_type': 'postgresql', 'configuration': {
        'host': 'db.example.invalid', 'port': 5432, 'database_name': 'metatables',
        'database_user': 'metatables', 'ssl_mode': 'disable'}}
    created = hosted.client.post('/runtime-source-candidates/', json=body)
    assert created.status_code == 201, created.text
    uid = created.json()['uid']
    updated = hosted.client.patch(f'/runtime-source-candidates/{uid}/', json={'display_name': 'Renamed connection'})
    assert updated.status_code == 200, updated.text
    assert updated.json()['display_name'] == 'Renamed connection'
    assert hosted.client.get(f'/runtime-source-candidates/{uid}/').json()['display_name'] == 'Renamed connection'
    removed = hosted.client.delete(f'/runtime-source-candidates/{uid}/')
    assert removed.status_code == 204, removed.text
    assert hosted.client.get('/runtime-source-candidates/').json()['count'] == 0


@pytest.mark.parametrize('outcome', ['not_found', 'unavailable', 'wrong_uid'])
def test_hosted_environment_is_never_claimed_verified_without_lookup(hosted, monkeypatch, outcome):
    from mainsequence.client.models_user import OrganizationEnvironment
    from mainsequence.client.utils import DoesNotExist

    def lookup(cls, uid, timeout=None):
        if outcome == 'not_found':
            raise DoesNotExist('Missing')
        if outcome == 'unavailable':
            raise RuntimeError('private upstream details')
        return SimpleNamespace(uid=str(uuid4()))
    monkeypatch.setattr(OrganizationEnvironment, 'get_by_uid', classmethod(lookup))
    response = hosted.client.get('/runtime-context/')
    assert response.status_code == 200
    assert response.json()['hosted_environment']['status'] == ('not_found' if outcome == 'not_found' else 'unavailable')
    assert 'private upstream details' not in response.text


def test_runtime_override_is_explicit_not_a_saveable_catalog_setting(hosted, monkeypatch):
    monkeypatch.setenv('METATABLES_DATA_SOURCE_UID', str(uuid4()))
    data = hosted.client.get('/runtime-context/').json()
    assert data['data_source_selection'] == 'runtime_binding'
    assert data['data_source'] is None
    assert data['data_source_error'] == 'runtime_not_initialized'


def test_scaffold_still_requires_authentication(hosted):
    hosted.client.headers.pop('X-MainSequence-Caller-Assertion')
    assert hosted.client.get('/runtime-context/').status_code == 401


@pytest.fixture(autouse=True)
def trusted_platform_admin_for_runtime_lifecycle(monkeypatch):
    monkeypatch.setattr("api.app.auth.boundary.sdk_actor_facts", lambda user_uid, *, local: (frozenset(), True))
