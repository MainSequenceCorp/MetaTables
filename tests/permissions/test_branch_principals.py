"""Roles for a branch's workloads (ADR 0029)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.app.routes import security
from metatables.api.backend.backends.access import DatabaseAccess
from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations import platform_principals as principals
from metatables.api.backend.operations.branch_access import declare_branch_access
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    Namespace,
    NamespaceGrant,
    SQLPrincipal,
)


def caller(*, branch=None, workload=True, teams=()):
    """A caller; a workload of ``branch`` when given one."""
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(teams),
                             check_workload=lambda: workload,
                             check_branch=(lambda required=False: branch) if branch else None)


SOURCE = uuid4()


@pytest.fixture
def session(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(DataSource(uid=SOURCE, created_by_user_uid=uuid4(), display_name="Runtime", class_type="sqlite",
                               configuration={}, is_default=True, is_runtime=True))
        session.commit()
        yield session
    engine.dispose()


def namespace(session, name, *grants):
    row, _ = CatalogRepository(session).get_or_create_namespace(data_source_uid=SOURCE, name=name)
    for kind, uid, role in grants:
        GrantRepository(session).set_namespace_grant(namespace_uid=row.uid, principal_kind=kind,
                                                     principal_uid=uid, role=role)
    session.flush()
    return row


def can(session, actor, row, action="tables.create"):
    return GrantRepository(session).may_access_namespace(namespace_uid=row.uid, actor=actor, action=action)


def branch_bindings(session, branch):
    return {(session.get(Namespace, g.namespace_uid).name, g.access_level, g.source)
            for g in session.scalars(select(NamespaceGrant).where(
                NamespaceGrant.principal_kind == "branch", NamespaceGrant.principal_uid == branch))}


def test_a_branch_binding_covers_every_workload_of_the_branch_and_nobody_else(session):
    branch = uuid4()
    orders = namespace(session, "orders", ("branch", branch, "editor"))
    renamed_job = caller(branch=branch)
    assert can(session, renamed_job, orders)
    assert not can(session, caller(branch=uuid4()), orders)
    assert not can(session, caller(workload=False), orders)


def test_a_migration_declares_its_branch_and_a_renamed_job_has_the_role_at_once(session):
    branch = uuid4()
    migrate = caller(branch=branch)
    orders = namespace(session, "orders", ("user", migrate.user_uid, "editor"))
    answer = declare_branch_access(session, migrate, {"Orders": "editor"})
    assert answer["applied"] and answer["namespaces"][0]["status"] == "declared"
    assert branch_bindings(session, branch) == {("orders", "editor", "declared")}
    # A Job recreated under a new key is a new User on the same branch.
    assert can(session, caller(branch=branch), orders, "namespaces.get")
    assert security.holds(session, caller(branch=branch), "namespace", orders.uid, "tables.update_data")


def test_the_next_declaration_replaces_the_last_and_keeps_explicit_bindings(session):
    branch = uuid4()
    migrate = caller(branch=branch)
    for name in ("orders", "reporting", "billing"):
        namespace(session, name, ("user", migrate.user_uid, "editor"))
    declare_branch_access(session, migrate, {"orders": "editor", "reporting": "editor"})
    owner_set = session.scalar(select(Namespace).where(Namespace.name == "billing"))
    GrantRepository(session).set_namespace_grant(namespace_uid=owner_set.uid, principal_kind="branch",
                                                 principal_uid=branch, role="data_viewer")
    answer = declare_branch_access(session, migrate, {"orders": "data_writer", "billing": "editor"})
    assert answer["removed"] == ["reporting"]
    assert {row["namespace"]: row["status"] for row in answer["namespaces"]} == {
        "billing": "explicit_binding_kept", "orders": "declared"}
    assert branch_bindings(session, branch) == {("orders", "data_writer", "declared"),
                                                ("billing", "data_viewer", "explicit")}
    assert declare_branch_access(session, migrate, {})["removed"] == ["orders"]


def test_a_declaration_never_exceeds_the_callers_reach(session):
    branch = uuid4()
    migrate = caller(branch=branch)
    namespace(session, "writes", ("user", migrate.user_uid, "data_writer"))
    namespace(session, "edits", ("user", migrate.user_uid, "editor"))
    namespace(session, "foreign")
    with pytest.raises(CatalogInvariantError):
        declare_branch_access(session, migrate, {"edits": "owner"})
    answer = declare_branch_access(session, migrate, {"writes": "editor", "foreign": "data_viewer",
                                                      "missing": "data_viewer", "edits": "editor"})
    codes = {row["namespace"]: (row["error"] or {}).get("code") for row in answer["namespaces"]}
    # data_writer lacks tables.create; a namespace without a role and a missing one are refused.
    assert codes == {"writes": "namespace_access_required", "foreign": "namespace_access_required",
                     "missing": "namespace_not_found", "edits": None}
    assert branch_bindings(session, branch) == {("edits", "editor", "declared")}


def test_a_person_or_a_workload_without_a_branch_declares_nothing(session):
    person = caller(workload=False, branch=uuid4())
    namespace(session, "orders", ("user", person.user_uid, "owner"))
    for actor in (person, caller(branch=None)):
        answer = declare_branch_access(session, actor, {"orders": "editor"})
        assert answer == {"applied": False, "branch_uid": None, "reason": "caller_has_no_branch",
                          "namespaces": [], "removed": []}
    assert session.scalars(select(NamespaceGrant).where(NamespaceGrant.principal_kind == "branch")).all() == []


def test_an_owner_grants_another_repositorys_branch_but_never_owner(session, monkeypatch):
    monkeypatch.setattr(security, "directory_candidates", lambda: ([], []))
    monkeypatch.setattr(security, "granted_workload_candidates", lambda uids: [])
    owner, billing = caller(workload=False), uuid4()
    reporting = namespace(session, "reporting", ("user", owner.user_uid, "owner"))
    session.commit()

    def change(actor, **body):
        current = security.grant_rows(session, "namespace", reporting.uid)
        return security.apply_changes(session, actor, "namespace", reporting.uid,
                                      security.AccessChanges(revision=security.revision(current), **body))

    document = change(owner, grant=[{"principal_kind": "branch", "principal_uid": billing, "role": "data_viewer"}])
    assert {(b["principal_kind"], b["role"], b["grant_source"]) for b in document["bindings"]} >= {
        ("branch", "data_viewer", "explicit")}
    assert security.holds(session, caller(branch=billing), "namespace", reporting.uid, "tables.get_data")
    assert not security.holds(session, caller(branch=billing), "namespace", reporting.uid, "tables.update_data")
    with pytest.raises(security.HTTPException) as refused:
        change(owner, grant=[{"principal_kind": "branch", "principal_uid": billing, "role": "owner"}])
    assert refused.value.status_code == 422
    with pytest.raises(security.HTTPException) as refused:
        change(caller(branch=billing), revoke=[{"principal_kind": "branch", "principal_uid": billing}])
    assert refused.value.status_code == 403  # Workloads never use the access routes.


def test_a_workloads_login_is_a_member_of_its_branch_role(session):
    branch, job = uuid4(), uuid4()
    orders = namespace(session, "orders", ("branch", branch, "data_viewer"))
    session.add(SQLPrincipal(user_uid=job, teams=[], is_admin=False, credential_revision="r", branch_uid=branch))
    session.flush()
    access = DatabaseAccess(SimpleNamespace(source=SimpleNamespace(uid=uuid4(), storage_access_mode="read_write")))
    plan = access.plan(session)
    login, branch_role = access.role("login", job), access.role("branch", branch)
    assert (login, branch_role) in {tuple(row) for row in plan["memberships"]}
    assert (branch_role, access.role("namespace", orders.uid)) in {tuple(row) for row in plan["memberships"]}


def test_the_platform_row_gives_a_workloads_branch_and_a_person_none(monkeypatch):
    job, person, branch = uuid4(), uuid4(), uuid4()
    rows = {
        str(job): principals.DirectoryUser.model_validate({
            "uid": str(job), "identity_type": "workload", "is_active": True, "job_uid": str(uuid4()),
            "code_repository_branch_uid": str(branch), "code_repository_uid": str(uuid4())}),
        str(person): principals.DirectoryUser.model_validate({
            "uid": str(person), "username": "ana", "is_active": True}),
    }
    monkeypatch.setattr(principals.DirectoryUser, "get_by_uid", classmethod(lambda cls, value: rows[value]))
    assert principals.caller_identity(job) == (True, branch)
    assert principals.caller_identity(person) == (False, None)


def test_a_team_binding_gives_its_workload_members_no_role(session):
    """Teams are for people and branches for workloads (#182)."""
    team, branch = uuid4(), uuid4()
    orders = namespace(session, "orders", ("team", team, "editor"), ("branch", branch, "data_viewer"))
    person, job = caller(workload=False, teams=[team]), caller(branch=branch, teams=[team])
    assert can(session, person, orders) and not can(session, job, orders)
    assert security.caller_role(session, job, "namespace", orders) == "data_viewer"  # Its branch's role.
    assert job.counted_team_uids == frozenset() and job.uncounted_team_uids == {team}
    assert person.counted_team_uids == {team} and person.uncounted_team_uids == frozenset()
    me = security.me_document(session, job, "namespace", orders)
    assert [(s["principal_kind"], s["role"]) for s in me["sources"]] == [("branch", "data_viewer")]
    assert [(s["principal_kind"], s["principal_uid"], s["role"]) for s in me["not_counted"]] == [
        ("team", str(team), "editor")]
    assert me["not_counted"][0]["reason"] == security.NOT_COUNTED_REASON
    assert security.me_document(session, person, "namespace", orders)["not_counted"] == []


def test_a_person_in_a_team_no_binding_names_is_never_asked_about(session):
    """Whether the caller is a workload is asked only when it is in a bound Team."""
    def unasked():
        raise AssertionError("asked whether the caller is a workload")
    person = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                               check_workload=unasked)
    assert person.counted_team_uids == frozenset()


def test_a_workloads_login_is_never_a_member_of_a_team_role(session):
    team, branch, job, person = uuid4(), uuid4(), uuid4(), uuid4()
    namespace(session, "orders", ("team", team, "data_viewer"))
    # Teams stored before the workload was last admitted give its login nothing either.
    session.add(SQLPrincipal(user_uid=job, teams=[str(team)], is_admin=False, credential_revision="r",
                             branch_uid=branch))
    session.add(SQLPrincipal(user_uid=person, teams=[str(team)], is_admin=False, credential_revision="r"))
    session.flush()
    access = DatabaseAccess(SimpleNamespace(source=SimpleNamespace(uid=uuid4(), storage_access_mode="read_write")))
    memberships = {tuple(row) for row in access.plan(session)["memberships"]}
    team_role = access.role("team", team)
    assert (access.role("login", job), team_role) not in memberships
    assert (access.role("login", person), team_role) in memberships
