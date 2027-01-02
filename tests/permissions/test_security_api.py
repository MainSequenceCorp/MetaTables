"""End-to-end roles (ADR 0024), administrative admission, recovery and audit invariants."""
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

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
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    GrantAudit,
    MetaTable,
    MetaTableGrant,
    Namespace,
)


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
            # Setup creates it. It owns the tables, so it gets access to a namespace's schema.
            connection.exec_driver_sql(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mt_owner') "
                "THEN CREATE ROLE mt_owner NOLOGIN; END IF; END $$")
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    writer, reader, stranger, admin, team = (uuid4() for _ in range(5))
    with Session(engine) as session:
        source_uid = uuid4()
        session.add(DataSource(uid=source_uid, created_by_user_uid=admin, display_name="Runtime", class_type="postgresql",
                               configuration={}, is_default=True, is_runtime=True))
        table = CatalogRepository(session).register_table(TableRegistration(data_source_uid=source_uid, physical_table_name="owned",
            management_mode="external_registered", schema_management_mode="external_registered", provisioning_status="active"))
        grants = GrantRepository(session)
        grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=writer, granted_by_user_uid=writer, role="owner")
        grants.set_table_grant(table_uid=table.uid, principal_kind="user", principal_uid=reader, granted_by_user_uid=writer, role="data_viewer")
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
    monkeypatch.setattr('metatables.api.app.routes.security.workloads_managed_by_caller', lambda uids: frozenset())
    # Teams a caller belongs to: in these tests, the Teams their admission carries.
    monkeypatch.setattr('metatables.api.app.routes.security.caller_team_memberships',
                        lambda uids, local: frozenset(UUID(str(uid)) for uid in uids if UUID(str(uid)) in local))
    with TestClient(app) as http:
        yield SimpleNamespace(http=http, app=app, caller=caller, writer=writer, reader=reader,
            stranger=stranger, admin=admin, team=team, uid=uid, engine=engine)
    if admin_engine is not None:
        with Session(engine) as session:
            namespaces = session.scalars(select(Namespace.name).where(Namespace.container == "managed")).all()
        with admin_engine.begin() as connection:
            for name in (schema, *namespaces):
                connection.exec_driver_sql(f'DROP SCHEMA "{name}" CASCADE')
        admin_engine.dispose()
    engine.dispose()


def change(f, kind_path, *, grant=(), revoke=()):
    """Apply grants and revokes against the revision the caller can read."""
    me = f.http.get(f"{kind_path}/access/me/")
    assert me.status_code == 200, me.text
    return f.http.post(f"{kind_path}/access/changes/", json={
        "revision": me.json()["revision"],
        "grant": [{"principal_kind": kind, "principal_uid": str(uid), "role": role} for kind, uid, role in grant],
        "revoke": [{"principal_kind": kind, "principal_uid": str(uid)} for kind, uid in revoke]})


def roles(document):
    return {(b["principal_kind"], b["principal_uid"]): b["role"] for b in document["bindings"]}


def test_roles_catalog_lists_every_role_with_its_texts(security):
    body = security.http.get("/access/roles/").json()
    assert [r["role"] for r in body["tables"]["roles"]] == [
        "metadata_viewer", "data_viewer", "data_writer", "editor", "owner"]
    owner = body["tables"]["roles"][-1]
    assert owner["principals"] == ["user", "team"] and owner["summary"] and owner["impact"] and owner["not_included"]
    assert "tables.create" in next(r for r in body["namespaces"]["roles"] if r["role"] == "editor")["actions"]
    assert {r["role"] for r in body["metatables"]["roles"]} == {"member", "administrator"}


def test_owner_grants_and_audit_survives_revocation(security):
    f = security
    path = f"/meta-tables/{f.uid}"
    before = f.http.get(f"{path}/access/").json()
    assert before["me"]["role"] == "owner" and before["can_manage"]
    saved = change(f, path, grant=[("user", f.stranger, "owner")])
    assert saved.status_code == 200, saved.text
    assert roles(saved.json())[("user", str(f.stranger))] == "owner"
    stale = f.http.post(f"{path}/access/changes/", json={"revision": before["revision"], "grant": [], "revoke": []})
    assert stale.status_code == 409
    f.caller[0] = AdmittedCaller(f.stranger)
    assert change(f, path, revoke=[("user", f.writer)]).status_code == 200
    f.caller[0] = AdmittedCaller(f.writer)
    assert f.http.get(f"{path}/access/").status_code == 404
    with Session(f.engine) as session:
        events = list(session.scalars(select(GrantAudit).where(GrantAudit.principal_uid == f.writer)))
        assert [(e.previous_access, e.new_access) for e in events] == [(None, "owner"), ("owner", None)]
        assert session.scalar(select(MetaTableGrant).where(MetaTableGrant.principal_uid == f.writer)) is None


def test_data_viewer_cannot_manage_access_and_admins_hold_every_action(security):
    f = security
    path = f"/meta-tables/{f.uid}"
    f.caller[0] = AdmittedCaller(f.reader)
    me = f.http.get(f"{path}/access/me/").json()
    assert me["role"] == "data_viewer" and "tables.get_data" in me["allowed_actions"]
    assert "tables.update_data" not in me["allowed_actions"]
    assert f.http.get(f"{path}/access/").status_code == 404
    assert change(f, path, grant=[("user", f.stranger, "data_viewer")]).status_code == 404
    assert f.http.get("/security/resources/").status_code == 403
    f.caller[0] = AdmittedCaller(f.admin, is_admin=True)
    body = f.http.get(f"{path}/access/").json()
    assert body["can_manage"] and body["me"]["role"] == "owner"
    assert {"source": "admin", "role": "owner"} in body["me"]["sources"]
    assert f.http.get("/security/resources/").status_code == 200
    saved = change(f, path, grant=[("user", f.admin, "owner")])
    assert roles(saved.json())[("user", str(f.admin))] == "owner"


def test_owners_see_only_the_teams_they_belong_to_as_candidates(security, monkeypatch):
    f = security
    monkeypatch.setattr("metatables.api.app.routes.security.directory_candidates", lambda: ([
        {"uid": str(f.stranger), "name": "Someone", "email": "someone@example.test"},
    ], [{"uid": str(f.team), "name": "Research"}]))
    path = f"/meta-tables/{f.uid}/access/"
    assert f.http.get(path).json()["candidate_teams"] == []
    assert change(f, f"/meta-tables/{f.uid}", grant=[("team", f.team, "data_viewer")]).status_code == 403
    f.caller[0] = AdmittedCaller(f.writer, active_team_uids=frozenset({f.team}))
    assert f.http.get(path).json()["candidate_teams"] == [{"uid": str(f.team), "name": "Research"}]
    assert change(f, f"/meta-tables/{f.uid}", grant=[("team", f.team, "data_viewer")]).status_code == 200


def test_owner_grants_a_workload_named_by_uid_and_explains_it(security, monkeypatch):
    """A workload User is granted like a person and named by its workload."""
    f = security
    worker, job = uuid4(), uuid4()
    named = {"uid": str(worker), "name": f"Job {job} (workload)", "email": None, "identity_type": "workload"}
    monkeypatch.setattr("metatables.api.app.routes.security.granted_workload_candidates",
                        lambda uids: [named] if str(worker) in uids else [])
    monkeypatch.setattr("metatables.api.app.routes.security.validate_principal", lambda kind, uid:
                        SimpleNamespace(uid=str(uid), is_active=True, identity_type="workload"))
    path = f"/meta-tables/{f.uid}"
    assert change(f, path, grant=[("user", worker, "owner")]).status_code == 422  # Never owner.
    assert change(f, path, grant=[("user", worker, "data_writer")]).status_code == 200
    assert named in f.http.get(f"{path}/access/").json()["candidate_users"]
    f.caller[0] = AdmittedCaller(worker)  # The workload's own requests now write rows.
    assert f.http.get(f"{path}/access/me/").json()["role"] == "data_writer"
    f.caller[0] = AdmittedCaller(f.writer)
    for action, allowed in (("tables.update_data", True), ("tables.migrate", False)):
        response = f.http.get(f"{path}/access/explain/", params={"user_uid": str(worker), "action": action})
        assert response.status_code == 200 and response.json()["allowed"] is allowed
    assert f.http.get(f"{path}/access/explain/", params={"action": "nonsense"}).status_code == 422


def test_explain_names_bound_teams_the_caller_cannot_see(security, monkeypatch):
    f = security
    f.caller[0] = AdmittedCaller(f.writer, active_team_uids=frozenset({f.team}))
    assert change(f, f"/meta-tables/{f.uid}", grant=[("team", f.team, "data_viewer")]).status_code == 200
    monkeypatch.setattr("metatables.api.app.routes.security.team_member_uids", lambda uids: ({}, list(uids)))
    response = f.http.get(f"/meta-tables/{f.uid}/access/explain/",
                          params={"user_uid": str(f.stranger), "action": "tables.get_data"})
    assert response.status_code == 200
    assert response.json()["allowed"] is False and response.json()["unreadable_team_uids"] == [str(f.team)]


def test_a_team_binding_is_not_counted_for_a_workload_and_explain_says_so(security, monkeypatch):
    """Teams are for people and branches for workloads (#182)."""
    f = security
    worker, path = uuid4(), f"/meta-tables/{f.uid}"
    f.caller[0] = AdmittedCaller(f.writer, active_team_uids=frozenset({f.team}))
    assert change(f, path, grant=[("team", f.team, "data_writer"), ("user", worker, "data_viewer")]).status_code == 200
    monkeypatch.setattr("metatables.api.app.routes.security.team_member_uids",
                        lambda uids: ({f.team: {str(worker), str(f.stranger)}}, []))
    kinds = {worker: "workload", f.stranger: None}
    monkeypatch.setattr("metatables.api.app.routes.security.validate_principal", lambda kind, uid:
                        SimpleNamespace(uid=str(uid), is_active=True, identity_type=kinds[uid]))

    def explained(user_uid):
        response = f.http.get(f"{path}/access/explain/", params={"user_uid": str(user_uid), "action": "tables.update_data"})
        assert response.status_code == 200, response.text
        return response.json()

    workload = explained(worker)
    assert workload["allowed"] is False and workload["role"] == "data_viewer"
    assert [(b["principal_kind"], b["principal_uid"], b["role"]) for b in workload["not_counted"]] == [
        ("team", str(f.team), "data_writer")]
    assert "branch" in workload["not_counted"][0]["reason"]
    person = explained(f.stranger)
    assert person["allowed"] is True and person["not_counted"] == []
    # The workload's own access/me says the same.
    f.caller[0] = AdmittedCaller(worker, active_team_uids=frozenset({f.team}), check_workload=lambda: True)
    me = f.http.get(f"{path}/access/me/").json()
    assert me["role"] == "data_viewer" and [b["principal_uid"] for b in me["not_counted"]] == [str(f.team)]


def test_a_workloads_manager_grants_it_up_to_their_own_role(security, monkeypatch):
    """A manager need not be an owner to give their own workload a role they hold."""
    f = security
    mine, other = uuid4(), uuid4()
    monkeypatch.setattr("metatables.api.app.routes.security.validate_principal", lambda kind, uid:
                        SimpleNamespace(uid=str(uid), is_active=True, identity_type="workload",
                                        managed_by_caller=uid == mine))
    path = f"/meta-tables/{f.uid}"
    f.caller[0] = AdmittedCaller(f.reader)
    assert change(f, path, grant=[("user", mine, "data_viewer")]).status_code == 200
    assert change(f, path, grant=[("user", mine, "data_writer")]).status_code == 403  # Above their own role.
    assert change(f, path, grant=[("user", other, "data_viewer")]).status_code == 404  # Not theirs.
    assert change(f, path, grant=[("user", f.stranger, "data_viewer")]).status_code == 404
    assert change(f, path, revoke=[("user", f.writer)]).status_code == 404  # Only owners change others.
    assert change(f, path, revoke=[("user", mine)]).status_code == 200
    with Session(f.engine) as session:
        actors = {e.actor_user_uid for e in session.scalars(select(GrantAudit).where(GrantAudit.principal_uid == mine))}
        assert actors == {f.reader}


def test_workloads_never_manage_access_or_create_namespaces(security):
    f = security
    f.caller[0] = AdmittedCaller(f.writer, check_workload=lambda: True)
    response = f.http.post(f"/meta-tables/{f.uid}/access/changes/", json={"revision": "any", "grant": []})
    assert response.status_code == 403
    assert f.http.post("/namespaces/", json={"name": "jobs"}).status_code == 403


def test_any_person_creates_a_namespace_and_owns_it(security):
    f = security
    f.caller[0] = AdmittedCaller(f.stranger)
    created = f.http.post("/namespaces/", json={"name": "CRM", "description": "Customer tables"})
    assert created.status_code == 201, created.text
    namespace = created.json()
    assert namespace["name"] == "crm"
    access = f.http.get(f"/namespaces/{namespace['uid']}/access/").json()
    assert roles(access) == {("user", str(f.stranger)): "owner"}
    taken = f.http.post("/namespaces/", json={"name": "crm"})
    assert taken.status_code == 409
    assert taken.json()["detail"]["owners"] == [{"principal_kind": "user", "principal_uid": str(f.stranger)}]
    f.caller[0] = AdmittedCaller(f.reader)
    assert f.http.post("/namespaces/", json={"name": "crm"}).json()["detail"]["owners"] == []


def test_managers_of_the_creating_workload_manage_the_namespaces_access(security, monkeypatch):
    """They see the namespace and its bindings and grant any role, but read no table (ADR 0024)."""
    f = security
    job, other = uuid4(), uuid4()
    source = uuid4()
    with Session(f.engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(data_source_uid=source, name="ledger", created_by_workload_uid=job)
        GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user",
                                                     principal_uid=job, role="editor", granted_by_user_uid=job)
        table = CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=source, physical_table_name="entries", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active", namespace_uid=namespace.uid))
        ns, entries = namespace.uid, table.uid
        session.commit()
    asked = []
    # The reader manages the Job; nobody else does.
    monkeypatch.setattr("metatables.api.app.routes.security.workloads_managed_by_caller", lambda uids: asked.append(
        set(uids)) or frozenset(uid for uid in uids if uid == job and f.caller[0].user_uid == f.reader))
    workloads = {job, other}
    monkeypatch.setattr("metatables.api.app.routes.security.validate_principal", lambda kind, uid: SimpleNamespace(
        uid=str(uid), is_active=True, identity_type="workload" if uid in workloads else "person"))
    path = f"/namespaces/{ns}"

    f.caller[0] = AdmittedCaller(f.stranger)
    assert f.http.get(f"{path}/").status_code == 404
    assert f.http.get(f"{path}/access/").status_code == 404
    assert "ledger" not in [n["name"] for n in f.http.get("/namespaces/").json()["results"]]

    f.caller[0] = AdmittedCaller(f.reader)
    asked.clear()
    assert [n["name"] for n in f.http.get("/namespaces/").json()["results"]] == ["ledger"]
    assert asked == [{job}]  # One platform read per request.
    assert f.http.get(f"{path}/").json()["relational_table_count"] == 0
    assert f.http.get(f"{path}/tables/").json()["count"] == 0  # No access to its tables.
    assert f.http.get(f"/meta-tables/{entries}/access/").status_code == 404
    assert f.http.patch(f"{path}/", json={"description": "x"}).status_code == 403
    access = f.http.get(f"{path}/access/").json()
    assert access["can_manage"] is True and access["created_by_workload_uid"] == str(job)
    assert access["me"]["role"] is None
    assert access["me"]["allowed_actions"] == ["namespaces.get", "namespaces.get_access", "namespaces.set_access"]
    assert access["me"]["sources"] == [{"source": "manager", "role": None, "workload_user_uid": str(job),
                                        "actions": access["me"]["allowed_actions"]}]
    assert change(f, path, grant=[("user", other, "owner")]).status_code == 422  # Never owner to a workload.
    assert change(f, path, grant=[("team", f.team, "editor")]).status_code == 403  # Not their Team.
    assert change(f, path, grant=[("user", f.stranger, "owner"), ("user", other, "editor")]).status_code == 200
    assert change(f, path, revoke=[("user", job)]).status_code == 200
    explained = f.http.get(f"{path}/access/explain/", params={"action": "namespaces.set_access"}).json()
    assert explained["allowed"] is True and explained["manager_status"] is True
    other_user = f.http.get(f"{path}/access/explain/",
                            params={"action": "namespaces.set_access", "user_uid": str(f.stranger)}).json()
    assert other_user["allowed"] is True and other_user["manager_status"] == "not shown for other Users"

    f.caller[0] = AdmittedCaller(f.stranger)  # Now its owner.
    assert roles(f.http.get(f"{path}/access/").json()) == {
        ("user", str(f.stranger)): "owner", ("user", str(other)): "editor"}
    f.caller[0] = AdmittedCaller(f.reader, check_workload=lambda: True)  # A workload never manages access.
    assert f.http.get(f"{path}/").status_code == 404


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
        namespace, _ = repo.get_or_create_namespace(data_source_uid=session.get(MetaTable, f.uid).data_source_uid, name='research')
        session.get(MetaTable, f.uid).namespace_uid = namespace.uid
        grants = GrantRepository(session)
        grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind='team', principal_uid=f.team, role="editor")
        session.commit()
        ns_uid = namespace.uid
    f.caller[0] = AdmittedCaller(f.stranger, active_team_uids=frozenset({f.team}))
    me = f.http.get(f'/meta-tables/{f.uid}/access/me/').json()
    assert me['role'] == 'editor' and me['sources'][0]['source'] == 'namespace'
    f.caller[0] = AdmittedCaller(f.stranger)
    assert f.http.get(f'/meta-tables/{f.uid}/access/me/').status_code == 404
    f.caller[0] = AdmittedCaller(f.admin, is_admin=True)
    assert change(f, f'/namespaces/{ns_uid}', revoke=[('team', f.team)]).status_code == 200
    f.caller[0] = AdmittedCaller(f.stranger, active_team_uids=frozenset({f.team}))
    assert f.http.get(f'/meta-tables/{f.uid}/access/me/').status_code == 404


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
    assert f.http.post(path, json={}).status_code == 409  # Admins hold every action (ADR 0024).



@pytest.mark.parametrize('model_name', ['MetaTable', 'TimeIndexMetaTable'])
def test_public_client_role_roundtrip(security, monkeypatch, model_name):
    from urllib.parse import urlsplit

    from metatables.models import base, meta_table, time_index
    f = security
    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    cls = {'MetaTable': meta_table.MetaTable, 'TimeIndexMetaTable': time_index.TimeIndexMetaTable}[model_name]
    monkeypatch.setattr(cls, 'build_session', classmethod(lambda cls: None))
    def transport(*, s, loaders, r_type, url, payload, time_out):
        return f.http.request(r_type, urlsplit(url).path, json=payload.get('json'), params=payload.get('params'))
    monkeypatch.setattr(base, 'make_request', transport)
    table = cls.model_construct(uid=str(f.uid))
    assert table.get_access()['me']['role'] == 'owner'
    assert 'tables.set_access' in table.allowed_actions()
    response = table.grant_role(str(f.stranger), 'owner')
    assert roles(response)[('user', str(f.stranger))] == 'owner'
    response = table.grant_role(str(f.stranger), 'data_viewer')
    assert roles(response)[('user', str(f.stranger))] == 'data_viewer'
    assert table.explain('tables.update_data', user_uid=str(f.stranger))['allowed'] is False
    response = table.revoke_role(str(f.stranger))
    assert ('user', str(f.stranger)) not in roles(response)


def test_ownership_moves_through_the_client_and_never_on_a_stale_team_answer(security, monkeypatch):
    from urllib.parse import urlsplit

    from metatables.api.app.auth.team_membership import FRESH_ROUTES
    from metatables.models import base
    from metatables.models.namespace import Namespace as ClientNamespace
    f = security
    old, new = uuid4(), uuid4()
    with Session(f.engine) as session:
        namespace, _ = CatalogRepository(session).get_or_create_namespace(
            data_source_uid=session.scalar(select(DataSource.uid)), name='moving')
        grants = GrantRepository(session)
        grants.set_owning_branch(namespace_uid=namespace.uid, branch_uid=old)
        grants.set_namespace_grant(namespace_uid=namespace.uid, principal_kind='user', principal_uid=f.writer, role='owner')
        uid = namespace.uid
        session.commit()
    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    monkeypatch.setattr(ClientNamespace, 'build_session', classmethod(lambda cls: None))
    def transport(*, s, loaders, r_type, url, payload, time_out):
        return f.http.request(r_type, urlsplit(url).path, json=payload.get('json'), params=payload.get('params'))
    monkeypatch.setattr(base, 'make_request', transport)
    access = ClientNamespace.model_construct(uid=str(uid)).set_owning_branch(str(new))
    assert {(b['principal_uid'], b['grant_source']) for b in access['bindings'] if b['principal_kind'] == 'branch'} == {
        (str(new), 'owning')}
    path = '/namespaces/{uid}/access/owning-branch/'
    assert ('POST', path) in FRESH_ROUTES and path in f.app.openapi()['paths']
    f.caller[0] = AdmittedCaller(f.stranger)
    assert f.http.post(path.format(uid=uid), json={'revision': '', 'branch_uid': str(old)}).status_code == 404
