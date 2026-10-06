"""End-to-end sharing, administrative admission, recovery and audit invariants."""
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, GrantAudit, MetaTableGrant


@pytest.fixture(params=["sqlite", "postgresql"])
def security(tmp_path, monkeypatch, request):
    admin_engine = None
    if request.param == "sqlite":
        engine = create_engine(f"sqlite:///{tmp_path / 'security.db'}")
    else:
        url = os.getenv("METATABLES_TEST_CATALOG_URL")
        if not url:
            pytest.skip("Temporary PostgreSQL catalog not configured")
        from sqlalchemy.engine import make_url
        url = make_url(url).set(drivername="postgresql+psycopg2")
        schema = "security_" + uuid4().hex
        admin_engine = create_engine(url)
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    writer, reader, stranger, admin, team = (uuid4() for _ in range(5))
    with Session(engine) as session:
        table = CatalogRepository(session).register_table(TableRegistration(data_source_uid=uuid4(), physical_table_name="owned",
            management_mode="external_registered", schema_management_mode="external_registered", provisioning_status="active"))
        grants = GrantRepository(session)
        grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=writer, can_edit=True, granted_by_user_uid=writer)
        grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=reader, granted_by_user_uid=writer)
        uid = table.uid
        session.commit()
    app = create_app()
    def sessions():
        with Session(engine) as session:
            yield session
    app.dependency_overrides[catalog_session] = sessions
    caller = [AdmittedCaller(writer)]
    app.dependency_overrides[admit_request] = lambda: caller[0]
    monkeypatch.setattr('metatables.api.app.routes.security.directory_candidates', lambda: ([], []))
    monkeypatch.setattr('metatables.api.app.routes.security.granted_workload_candidates', lambda uids: [])
    monkeypatch.setattr('metatables.api.app.routes.security.team_member_uids', lambda uids: ({}, []))
    monkeypatch.setattr('metatables.api.app.routes.security.validate_principal', lambda *args: None)
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, app=app, caller=caller, writer=writer, reader=reader,
            stranger=stranger, admin=admin, team=team, uid=uid, engine=engine)
    engine.dispose()
    if admin_engine is not None:
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


def test_writer_shares_and_audit_survives_revocation(security):
    f = security
    path = f"/meta-tables/{f.uid}/permissions"
    before = f.http.get(path).json()
    assert before['effective_access'] == 'writer'
    before['assignments']['view']['users'].append(str(f.stranger))
    before['assignments']['edit']['users'].append(str(f.stranger))
    payload = {'assignments': before['assignments'], 'revision': before['revision']}
    saved = f.http.put(path, json=payload)
    assert saved.status_code == 200, saved.text
    assert f.http.put(path, json=payload).status_code == 409
    f.caller[0] = AdmittedCaller(f.stranger)
    current = f.http.get(path).json()
    assert current['effective_access'] == 'writer'
    current['assignments']['view']['users'].remove(str(f.writer))
    current['assignments']['edit']['users'].remove(str(f.writer))
    assert f.http.put(path, json={'assignments': current['assignments'], 'revision': current['revision']}).status_code == 200
    f.caller[0] = AdmittedCaller(f.writer)
    assert f.http.get(path).status_code == 404
    with Session(f.engine) as session:
        events = list(session.scalars(select(GrantAudit).where(GrantAudit.principal_uid == f.writer)))
        assert [(e.previous_access, e.new_access) for e in events] == [(None, 'writer'), ('writer', None)]
        assert session.scalar(select(MetaTableGrant).where(MetaTableGrant.principal_uid == f.writer)) is None


def test_reader_cannot_share_and_admin_can_recover_without_implicit_table_rights(security):
    f = security
    path = f"/meta-tables/{f.uid}/permissions"
    f.caller[0] = AdmittedCaller(f.reader)
    body = f.http.get(path).json()
    assert body['effective_access'] == 'reader' and not body['can_edit']
    assert f.http.put(path, json={'assignments': body['assignments'], 'revision': body['revision']}).status_code == 404
    assert f.http.get('/security/resources/').status_code == 403
    f.caller[0] = AdmittedCaller(f.admin, is_admin=True)
    body = f.http.get(path).json()
    assert body['can_edit'] and body['effective_access'] is None
    assert f.http.get('/security/resources/').status_code == 200
    body['assignments']['view']['users'].append(str(f.admin))
    body['assignments']['edit']['users'].append(str(f.admin))
    saved = f.http.put(path, json={'assignments': body['assignments'], 'revision': body['revision']})
    assert saved.json()['effective_access'] == 'writer'


def test_reader_sees_assigned_names_without_unrelated_directory_candidates(security, monkeypatch):
    f = security
    monkeypatch.setattr('metatables.api.app.routes.security.directory_candidates', lambda: ([
        {'uid': str(f.writer), 'name': 'Alice Writer', 'email': 'alice@example.test'},
        {'uid': str(f.reader), 'name': 'Bob Reader', 'email': 'bob@example.test'},
        {'uid': str(f.stranger), 'name': 'Unrelated user', 'email': 'other@example.test'},
    ], [{'uid': str(f.team), 'name': 'Unrelated team'}]))
    f.caller[0] = AdmittedCaller(f.reader)
    body = f.http.get(f'/meta-tables/{f.uid}/permissions').json()
    assert not body['can_edit']
    assert {user['name'] for user in body['candidate_users']} == {'Alice Writer', 'Bob Reader'}
    assert body['candidate_teams'] == []
    f.caller[0] = AdmittedCaller(f.writer)
    body = f.http.get(f'/meta-tables/{f.uid}/permissions').json()
    assert len(body['candidate_users']) == 3 and len(body['candidate_teams']) == 1


def test_writer_shares_with_a_workload_named_by_uid(security, monkeypatch):
    """A workload User is granted like a person (ADR 0002) and named by its workload."""
    f = security
    worker, job = uuid4(), uuid4()
    named = {'uid': str(worker), 'name': f'Job {job} (workload)', 'email': None, 'identity_type': 'workload'}
    monkeypatch.setattr('metatables.api.app.routes.security.granted_workload_candidates',
                        lambda uids: [named] if str(worker) in uids else [])
    path = f"/meta-tables/{f.uid}/permissions"
    body = f.http.get(path).json()
    assert named not in body['candidate_users']
    body['assignments']['view']['users'].append(str(worker))
    saved = f.http.put(path, json={'assignments': body['assignments'], 'revision': body['revision']})
    assert saved.status_code == 200, saved.text
    assert named in f.http.get(path).json()['candidate_users']
    f.caller[0] = AdmittedCaller(worker)  # The workload's own requests now read the table.
    assert f.http.get(path).json()['effective_access'] == 'reader'
    f.caller[0] = AdmittedCaller(f.writer)
    response = f.http.get(f'/meta-tables/{f.uid}/effective-access/', params={'user_uid': str(worker)})
    assert response.status_code == 200 and response.json()['effective_access'] == 'reader'


def test_effective_access_names_granted_teams_the_caller_cannot_see(security, monkeypatch):
    f = security
    path = f"/meta-tables/{f.uid}/permissions"
    body = f.http.get(path).json()
    body['assignments']['view']['teams'].append(str(f.team))
    assert f.http.put(path, json={'assignments': body['assignments'], 'revision': body['revision']}).status_code == 200
    monkeypatch.setattr('metatables.api.app.routes.security.team_member_uids', lambda uids: ({}, list(uids)))
    response = f.http.get(f'/meta-tables/{f.uid}/effective-access/', params={'user_uid': str(f.stranger)})
    assert response.status_code == 200
    assert response.json()['effective_access'] is None and response.json()['unreadable_team_uids'] == [str(f.team)]


def test_a_workloads_manager_grants_it_up_to_their_own_access(security, monkeypatch):
    """ADR-0048 section 5: a manager need not be a Writer to give their own workload Reader."""
    f = security
    mine, other = uuid4(), uuid4()
    monkeypatch.setattr('metatables.api.app.routes.security.validate_principal', lambda kind, uid:
                        SimpleNamespace(uid=str(uid), is_active=True, identity_type='workload',
                                        managed_by_caller=uid == mine))
    path = f"/meta-tables/{f.uid}/permissions"
    f.caller[0] = AdmittedCaller(f.reader)

    def save(change):
        body = f.http.get(path).json()
        change(body['assignments'])
        return f.http.put(path, json={'assignments': body['assignments'], 'revision': body['revision']})

    assert save(lambda a: a['view']['users'].append(str(mine))).status_code == 200
    assert str(mine) in f.http.get(path).json()['assignments']['view']['users']
    assert save(lambda a: (a['view']['users'].append(str(mine)), a['edit']['users'].append(str(mine)))).status_code == 403
    assert save(lambda a: a['view']['users'].append(str(other))).status_code == 404  # Not theirs.
    assert save(lambda a: a['view']['users'].append(str(f.stranger))).status_code == 404
    assert save(lambda a: (a['view']['users'].remove(str(f.writer)),
                           a['edit']['users'].remove(str(f.writer)))).status_code == 404  # Only Writers change others.
    assert save(lambda a: a['view']['users'].remove(str(mine))).status_code == 200
    assert str(mine) not in f.http.get(path).json()['assignments']['view']['users']
    with Session(f.engine) as session:
        actors = {e.actor_user_uid for e in session.scalars(select(GrantAudit).where(GrantAudit.principal_uid == mine))}
        assert actors == {f.reader}


def test_principal_search_reads_the_callers_directory(security, monkeypatch):
    f = security
    found = {'users': [{'uid': str(uuid4()), 'name': 'Job nightly (workload)', 'email': None,
                        'identity_type': 'workload', 'managed_by_caller': True}], 'teams': []}
    searched = []
    monkeypatch.setattr('metatables.api.app.routes.security.search_principals',
                        lambda text: searched.append(text) or (found['users'], found['teams']))
    assert f.http.get('/security/principals/', params={'search': 'nightly'}).json() == found
    assert searched == ['nightly']
    assert f.http.get('/security/principals/', params={'search': ''}).status_code == 422

    def unavailable(text):
        raise RuntimeError('platform down')

    monkeypatch.setattr('metatables.api.app.routes.security.search_principals', unavailable)
    assert f.http.get('/security/principals/', params={'search': 'nightly'}).status_code == 503


@pytest.mark.parametrize('method,path,body', [
    ('POST', '/runtime-bootstrap/configure/', {'class_type': 'sqlite', 'display_name': 'No'}),
    ('POST', '/runtime-bootstrap/migrate/', {}), ('POST', '/runtime-bootstrap/activate/', {}),
    ('POST', '/runtime-bootstrap/destroy-local/', {'path':'/tmp/no'}),
    ('POST', '/data-sources/', {'class_type':'postgresql', 'display_name':'No', 'configuration':{}}),
    ('PATCH', '/data-sources/{uid}/', {'configuration': {'host': 'replacement.invalid'}}),
    ('PATCH', '/data-sources/{uid}/', {'is_default': True}),
    ('PATCH', '/data-sources/{uid}/', {'storage_access_mode': 'disabled'}),
    ('DELETE', '/data-sources/{uid}/', None),
    ('POST', '/data-sources/{uid}/validate/', {}),
    ('GET', '/security/resources/', None),
    ('GET', '/security/access-history/?kind=table&uid={uid}', None),
    ('POST', '/security/namespaces/', {'name': 'unauthorized'}),
    ('PUT', '/namespaces/{uid}/permissions', {'revision': 'forged', 'assignments': {
        'view': {'users': [], 'teams': []}, 'edit': {'users': [], 'teams': []}}}),
])
@pytest.mark.parametrize('role', ['writer', 'reader', 'stranger'])
def test_admin_admission_precedes_catalog_and_bootstrap(security, method, path, body, role):
    f = security
    f.caller[0] = AdmittedCaller(getattr(f, role))
    def unavailable():
        raise AssertionError('Non-admin must be denied before catalog access')
    f.app.dependency_overrides[catalog_session] = unavailable
    # Caller-supplied flags and creator attribution never establish authority.
    if isinstance(body, dict):
        body = {**body, 'is_admin': True, 'created_by_user_uid': str(f.admin)}
    response = f.http.request(method, path.format(uid=f.uid), json=body,
                              headers={'X-Is-Admin': 'true', 'X-User-Uid': str(f.admin)})
    assert response.status_code == 403, response.text


def test_live_team_and_namespace_contributions(security):
    f = security
    with Session(f.engine) as session:
        repo = CatalogRepository(session)
        namespace, _ = repo.get_or_create_namespace(name='research')
        repo.assign_namespace(table_uid=f.uid, namespace_uid=namespace.uid)
        grants = GrantRepository(session)
        grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind='team', principal_uid=f.team, can_edit=True)
        session.commit()
        ns_uid = namespace.uid
    f.caller[0] = AdmittedCaller(f.stranger, active_team_uids=frozenset({f.team}))
    path = f'/meta-tables/{f.uid}/permissions'
    body = f.http.get(path).json()
    assert body['effective_access'] == 'writer'
    assert body['contributions'][0]['source'] == 'namespace'
    f.caller[0] = AdmittedCaller(f.stranger)
    assert f.http.get(path).status_code == 404
    f.caller[0] = AdmittedCaller(f.admin, is_admin=True)
    path_ns = f'/namespaces/{ns_uid}/permissions'
    body = f.http.get(path_ns).json()
    body['assignments'] = {'view': {'users': [], 'teams': []}, 'edit': {'users': [], 'teams': []}}
    assert f.http.put(path_ns, json={'assignments': body['assignments'], 'revision': body['revision']}).status_code == 200
    f.caller[0] = AdmittedCaller(f.stranger, active_team_uids=frozenset({f.team}))
    assert f.http.get(path).status_code == 404


def test_external_deletion_only_unregisters_and_retains_history(security):
    f = security
    from metatables.api.app.routes.table_delete import data_source_provider, physical_table_deleter
    f.app.dependency_overrides[data_source_provider] = lambda: None
    f.app.dependency_overrides[physical_table_deleter] = lambda: lambda **kwargs: pytest.fail("External table storage must never be dropped")
    result = f.http.delete(f'/meta-tables/{f.uid}/')
    assert result.status_code == 204
    with Session(f.engine) as session:
        assert len(list(session.scalars(select(GrantAudit).where(GrantAudit.target_uid == f.uid)))) == 4


def test_external_tables_cannot_request_migration_connections(security, monkeypatch):
    from mainsequence.client import Secret

    from metatables.api.app.routes.table_introspection import data_source_provider
    monkeypatch.setattr(Secret, 'get_by_uid', lambda *a, **kw: pytest.fail('No credential lookup'))
    f = security
    f.app.dependency_overrides[data_source_provider] = lambda: None
    path = f'/meta-tables/{f.uid}/migration-connection/'
    result = f.http.post(path, json={})
    assert result.status_code == 409
    assert result.json()['detail'] == 'MetaTable is not Alembic managed.'
    assert not {'uri', 'tls', 'connection', 'password'}.intersection(result.json())
    f.caller[0] = AdmittedCaller(f.reader)
    assert f.http.post(path, json={}).status_code == 404
    f.caller[0] = AdmittedCaller(f.admin, is_admin=True)
    assert f.http.post(path, json={}).status_code == 404  # Admin needs table authority too.


@pytest.mark.parametrize('model_name', ['MetaTable', 'TimeIndexMetaTable'])
def test_public_client_access_roundtrip(security, monkeypatch, model_name):
    from urllib.parse import urlsplit

    from metatables import models
    f = security
    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    cls = getattr(models, model_name)
    monkeypatch.setattr(cls, 'build_session', classmethod(lambda cls: None))
    def transport(*, s, loaders, r_type, url, payload, time_out):
        return f.http.request(r_type, urlsplit(url).path, json=payload.get('json'), params=payload.get('params'))
    monkeypatch.setattr(models, 'make_request', transport)
    table = cls.model_construct(uid=str(f.uid))
    assert table.get_access()['effective_access'] == 'writer'
    response = table.set_access(str(f.stranger), access_level='writer')
    assert str(f.stranger) in response['assignments']['edit']['users']
    response = table.set_access(str(f.stranger), access_level='reader')
    assert str(f.stranger) not in response['assignments']['edit']['users']
    assert table.get_effective_access()['effective_access'] == 'writer'
    response = table.revoke_access(str(f.stranger))
    assert str(f.stranger) not in response['assignments']['view']['users']


def test_effective_access_previews_independent_contributions_without_mutation(security, monkeypatch):
    f = security
    with Session(f.engine) as session:
        repo = CatalogRepository(session)
        namespace, _ = repo.get_or_create_namespace(name='preview')
        repo.assign_namespace(table_uid=f.uid, namespace_uid=namespace.uid)
        grant, _ = GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid,
            principal_kind='team', principal_uid=f.team, can_edit=True)
        grant_uid = grant.uid
        session.commit()
    # The reader's Teams come from the members of the granted Teams the caller can see.
    monkeypatch.setattr('metatables.api.app.routes.security.team_member_uids',
                        lambda uids: ({team: {str(f.reader)} for team in uids}, []))
    response = f.http.get(f'/meta-tables/{f.uid}/effective-access/',
        params={'user_uid': str(f.reader), 'without_grant_uid': str(grant_uid)})
    assert response.status_code == 200
    assert response.json()['effective_access'] == 'writer'
    assert response.json()['remaining_access'] == 'reader'
    assert len(response.json()['remaining_contributions']) == 1
    f.caller[0] = AdmittedCaller(f.reader, active_team_uids=frozenset({f.team}))
    assert f.http.get(f'/meta-tables/{f.uid}/permissions').json()['effective_access'] == 'writer'
    f.caller[0] = AdmittedCaller(f.reader)
    assert f.http.get(f'/meta-tables/{f.uid}/effective-access/', params={'user_uid': str(f.writer)}).status_code == 404
