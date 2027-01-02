"""A namespace is owned by a code repository branch (ADR 0029, #182)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables.api.app.routes import security
from metatables.api.backend.backends.access import DatabaseAccess
from metatables.api.backend.domain.catalog_rules import CatalogAccessError, CatalogInvariantError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations import platform_principals as principals
from metatables.api.backend.operations.branch_access import declare_branch_access
from metatables.api.backend.operations.namespace_owners import resolve_namespace_owners
from metatables.api.backend.operations.namespaces import admit_namespace
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import OWNING, GrantRepository, owning_branch
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    GrantAudit,
    MetaTable,
    Namespace,
    NamespaceGrant,
    SQLSecurityState,
)

SOURCE = uuid4()


def caller(*, branch=None, workload=True):
    """A caller; a workload of ``branch`` when given one."""
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                             check_workload=lambda: workload,
                             check_branch=(lambda required=False: branch) if branch else None)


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


def bindings(session, namespace):
    return {(g.principal_kind, g.principal_uid, g.access_level, g.source) for g in session.scalars(
        select(NamespaceGrant).where(NamespaceGrant.namespace_uid == namespace.uid))}


def can_create(session, actor, namespace):
    return GrantRepository(session).may_access_namespace(namespace_uid=namespace.uid, actor=actor,
                                                         action="tables.create")


def test_a_workloads_branch_owns_the_namespace_it_creates_and_a_recreated_job_keeps_it(session):
    branch = uuid4()
    job = caller(branch=branch)
    _, orders = admit_namespace(session, job, source_uid=SOURCE, name="orders")
    # No binding names the Job's User: it dies with the Job.
    assert bindings(session, orders) == {("branch", branch, "editor", OWNING)}
    assert orders.created_by_workload_uid == job.user_uid  # Whoever manages the Job manages access.
    assert owning_branch(session, orders.uid) == branch
    recreated = caller(branch=branch)
    assert can_create(session, recreated, orders)
    admit_namespace(session, recreated, source_uid=SOURCE, name="orders")
    assert not can_create(session, caller(branch=uuid4()), orders)
    assert not can_create(session, caller(workload=False), orders)


def test_an_external_workload_and_a_person_create_namespaces_as_before(session):
    external, person = caller(), caller(workload=False)
    _, feeds = admit_namespace(session, external, source_uid=SOURCE, name="feeds")
    _, notes = admit_namespace(session, person, source_uid=SOURCE, name="notes")
    assert bindings(session, feeds) == {("user", external.user_uid, "editor", "creator")}
    assert bindings(session, notes) == {("user", person.user_uid, "owner", "creator")}
    assert owning_branch(session, feeds.uid) is None and owning_branch(session, notes.uid) is None


def test_nothing_but_ownership_changes_or_removes_the_owning_binding(session, monkeypatch):
    monkeypatch.setattr(security, "directory_candidates", lambda: ([], []))
    monkeypatch.setattr(security, "granted_workload_candidates", lambda uids: [])
    branch, other = uuid4(), uuid4()
    admin = TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(), is_admin=True)
    _, orders = admit_namespace(session, caller(branch=branch), source_uid=SOURCE, name="orders")
    session.commit()

    def change(**body):
        current = security.grant_rows(session, "namespace", orders.uid)
        return security.apply_changes(session, admin, "namespace", orders.uid,
                                      security.AccessChanges(revision=security.revision(current), **body))

    for body in ({"revoke": [{"principal_kind": "branch", "principal_uid": branch}]},
                 {"grant": [{"principal_kind": "branch", "principal_uid": branch, "role": "data_viewer"}]}):
        with pytest.raises(security.HTTPException) as refused:
            change(**body)
        assert refused.value.status_code == 409 and str(branch) in refused.value.detail
    repository = GrantRepository(session)
    with pytest.raises(CatalogInvariantError):
        repository.revoke_namespace_grant(namespace_uid=orders.uid, principal_kind="branch", principal_uid=branch)
    with pytest.raises(CatalogInvariantError):
        repository.set_namespace_grant(namespace_uid=orders.uid, principal_kind="branch", principal_uid=branch,
                                       role="data_viewer")
    with pytest.raises(CatalogInvariantError):  # At most one owner.
        repository.set_owning_branch(namespace_uid=orders.uid, branch_uid=other)
    # Sharing with another application stays an owner's grant, as before.
    change(grant=[{"principal_kind": "branch", "principal_uid": other, "role": "data_viewer"}])
    assert ("branch", other, "data_viewer", "explicit") in bindings(session, orders)


@pytest.fixture
def move(session, monkeypatch):
    """Move a namespace's ownership as ``actor``, against the access it has now."""
    monkeypatch.setattr(security, "directory_candidates", lambda: ([], []))
    monkeypatch.setattr(security, "granted_workload_candidates", lambda uids: [])
    monkeypatch.setattr(security, "workloads_managed_by_caller", lambda uids: frozenset())

    def run(actor, namespace, branch, revision=None):
        current = security.revision(security.grant_rows(session, "namespace", namespace.uid))
        return security.move_ownership(session, actor, namespace.uid,
                                       security.OwningBranch(revision=revision or current, branch_uid=branch))
    return run


def an_admin():
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(), is_admin=True)


def test_ownership_moves_to_the_applications_new_branch(session, move):
    """An application moved to another repository, and its old branch was deleted (#190)."""
    old, new, admin = uuid4(), uuid4(), an_admin()
    old_job = caller(branch=old)
    _, orders = admit_namespace(session, old_job, source_uid=SOURCE, name="orders")
    GrantRepository(session).set_namespace_grant(namespace_uid=orders.uid, principal_kind="branch", principal_uid=new,
                                                 role="editor", granted_by_user_uid=admin.user_uid)
    session.commit()
    document = move(admin, orders, new)
    assert [(b["principal_uid"], b["role"], b["grant_source"]) for b in document["bindings"]] == [
        (str(new), "editor", OWNING)]
    # Nothing is left of the deleted branch, and the new one is an owner like any other.
    assert bindings(session, orders) == {("branch", new, "editor", OWNING)}
    assert owning_branch(session, orders.uid) == new
    assert not can_create(session, caller(branch=old), orders)
    job = caller(branch=new)
    admit_namespace(session, job, source_uid=SOURCE, name="orders")
    assert declare_branch_access(session, job, {"orders": "editor"})["namespaces"][0]["status"] == "owned"
    # The history says who moved it, also where the new branch already held editor.
    moved = session.scalars(select(GrantAudit).where(GrantAudit.reason == "ownership_moved")).all()
    assert {(a.principal_uid, a.previous_access, a.new_access, a.actor_user_uid) for a in moved} == {
        (old, "editor", None, admin.user_uid), (new, "editor", "editor", admin.user_uid)}
    # MetaTables' next deployment would still read the old branch from who created it.
    report = resolve_namespace_owners(session, lambda uid: (True, old))
    assert report["resolved"] == [] and owning_branch(session, orders.uid) == new


def test_the_database_roles_follow_a_moved_namespace(session, move):
    old, new = uuid4(), uuid4()
    _, orders = admit_namespace(session, caller(branch=old), source_uid=SOURCE, name="orders")
    session.commit()
    access = DatabaseAccess(SimpleNamespace(source=SimpleNamespace(uid=SOURCE, storage_access_mode="read_write")))

    def writers():
        """The branches whose database role writes the namespace's tables."""
        members = {tuple(row) for row in access.plan(session)["memberships"]}
        return {branch for branch in (old, new)
                if (access.role("branch", branch, True), access.role("namespace", orders.uid, True)) in members}

    assert writers() == {old}
    move(an_admin(), orders, new)
    assert writers() == {new}


def test_a_namespace_without_an_owner_is_given_one_and_the_owner_it_has_is_left_alone(session, move):
    branch, admin = uuid4(), an_admin()
    _, feeds = admit_namespace(session, caller(), source_uid=SOURCE, name="feeds")
    before = bindings(session, feeds)
    session.commit()
    move(admin, feeds, branch)
    assert bindings(session, feeds) == before | {("branch", branch, "editor", OWNING)}
    history = len(session.scalars(select(GrantAudit)).all())
    move(admin, feeds, branch)
    assert bindings(session, feeds) == before | {("branch", branch, "editor", OWNING)}
    assert len(session.scalars(select(GrantAudit)).all()) == history


def test_only_people_who_decide_a_namespaces_access_move_its_ownership(session, move, monkeypatch):
    old, new = uuid4(), uuid4()
    job = caller(branch=old)
    _, orders = admit_namespace(session, job, source_uid=SOURCE, name="orders")
    people = {role: caller(workload=False) for role in ("owner", "editor")}
    for role, person in people.items():
        GrantRepository(session).set_namespace_grant(namespace_uid=orders.uid, principal_kind="user",
                                                     principal_uid=person.user_uid, role=role)
    session.commit()
    stranger = caller(workload=False)
    # Not even the owning branch gives its namespace away: workloads change no access.
    for actor, status in ((job, 403), (caller(branch=new), 403), (people["editor"], 404), (stranger, 404)):
        with pytest.raises(security.HTTPException) as refused:
            move(actor, orders, new)
        assert refused.value.status_code == status
        assert owning_branch(session, orders.uid) == old
    with pytest.raises(security.HTTPException) as stale:
        move(people["owner"], orders, new, revision="read earlier")
    assert stale.value.status_code == 409 and owning_branch(session, orders.uid) == old
    move(people["owner"], orders, new)
    assert owning_branch(session, orders.uid) == new
    # Whoever manages the workload that created it decides its access too (ADR 0024).
    monkeypatch.setattr(security, "workloads_managed_by_caller", lambda uids: frozenset({job.user_uid}))
    session.info.pop("managed_workloads", None)
    move(stranger, orders, old)
    assert owning_branch(session, orders.uid) == old


def test_the_owning_branch_declares_and_its_declaration_leaves_ownership_alone(session):
    branch = uuid4()
    job = caller(branch=branch)
    _, orders = admit_namespace(session, job, source_uid=SOURCE, name="orders")
    admit_namespace(session, caller(workload=False), source_uid=SOURCE, name="shared")
    # A recreated Job of the branch declares at once: no person acts.
    result = declare_branch_access(session, caller(branch=branch), {"orders": "data_writer", "shared": "data_viewer"})
    rows = {row["namespace"]: row for row in result["namespaces"]}
    assert rows["orders"]["status"] == "owned" and rows["orders"]["role"] == "editor"
    assert rows["shared"]["status"] == "refused"
    assert "once" not in rows["shared"]["error"]["detail"]
    assert bindings(session, orders) == {("branch", branch, "editor", OWNING)}
    # Declaring nothing removes declared bindings only.
    assert declare_branch_access(session, caller(branch=branch), {})["removed"] == []
    assert bindings(session, orders) == {("branch", branch, "editor", OWNING)}


def test_a_workload_refused_on_another_applications_namespace_is_told_whose_it_is(session):
    owner, intruder = uuid4(), uuid4()
    admit_namespace(session, caller(branch=owner), source_uid=SOURCE, name="orders")
    with pytest.raises(CatalogAccessError) as refused:
        admit_namespace(session, caller(branch=intruder), source_uid=SOURCE, name="orders")
    detail = refused.value.detail
    assert detail["code"] == "namespace_access_required" and detail["owning_branch_uid"] == str(owner)
    assert "another application's" in detail["message"] and "of your own" in detail["message"]
    # Or it is the same application, in a new repository (#190).
    assert f"ownership to branch {intruder}" in detail["message"]


def namespace_with_tables(session, name, *creators, created_by=None):
    namespace, _ = CatalogRepository(session).get_or_create_namespace(data_source_uid=SOURCE, name=name, created_by_workload_uid=created_by)
    for index, creator in enumerate(creators):
        table = MetaTable(data_source_uid=SOURCE, namespace_uid=namespace.uid,
                          physical_table_name=f"{name}_{index}", kind="relational",
                          management_mode="external_registered", schema_management_mode="external_registered",
                          provisioning_status="active", created_by_user_uid=creator)
        session.add(table)
    session.flush()
    return namespace


def test_existing_namespaces_get_the_one_branch_their_workloads_registered_from(session):
    markets, erp, external, person, unreadable = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    old_job, new_job, erp_job = uuid4(), uuid4(), uuid4()
    platform = {old_job: (True, markets), new_job: (True, markets), erp_job: (True, erp),
                external: (True, None), person: (False, None)}
    asked = []

    def identity(uid):
        asked.append(uid)
        if uid == unreadable:
            raise principals.PrincipalUnavailable("down")
        return platform[uid]

    owned = namespace_with_tables(session, "markets", old_job, new_job, person, person)
    declared = namespace_with_tables(session, "erp", erp_job)
    GrantRepository(session).set_namespace_grant(namespace_uid=declared.uid, principal_kind="branch",
                                                 principal_uid=erp, role="data_writer", source="declared")
    two = namespace_with_tables(session, "mixed", old_job, erp_job)
    unowned = namespace_with_tables(session, "workspaces", external)
    people = namespace_with_tables(session, "notes", person)
    failed = namespace_with_tables(session, "failed", unreadable, old_job)
    empty = namespace_with_tables(session, "empty", created_by=new_job)
    before = {row.uid: bindings(session, row) for row in (two, unowned, people, failed)}

    preview = resolve_namespace_owners(session, identity, apply=False)
    assert {row["namespace"] for row in preview["resolvable"]} == {"markets", "erp", "empty"}
    assert owning_branch(session, owned.uid) is None  # Reporting writes nothing.

    report = resolve_namespace_owners(session, identity)
    assert {row["namespace"]: row["branch_uid"] for row in report["resolved"]} == {
        "markets": str(markets), "erp": str(erp), "empty": str(markets)}
    assert {row["namespace"]: row["reason"] for row in report["unresolved"]} == {
        "mixed": "several_branches", "workspaces": "workloads_without_branch", "notes": "no_workload",
        "failed": "platform_read_failed"}
    assert next(row for row in report["unresolved"] if row["namespace"] == "failed")["user_uids"] == [str(unreadable)]
    assert report["owned"] == 3
    # The branch's declared binding became the owning one.
    assert bindings(session, declared) == {("branch", erp, "editor", OWNING)}
    assert owning_branch(session, empty.uid) == markets
    assert {row.uid: bindings(session, row) for row in (two, unowned, people, failed)} == before

    # Idempotent: resolved namespaces are not read again and nothing changes.
    asked.clear()
    again = resolve_namespace_owners(session, identity)
    assert again["resolved"] == [] and again["owned"] == 3
    assert new_job not in asked and erp_job in asked  # Only unresolved namespaces are read.
    assert {row["namespace"] for row in again["unresolved"]} == {"mixed", "workspaces", "notes", "failed"}


def test_the_deployment_records_owners_and_applies_them_in_its_security_step(session, monkeypatch):
    from metatables.api.app import bootstrap

    branch, job = uuid4(), uuid4()
    namespace_with_tables(session, "orders", job)
    session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest={"roles": {}}))
    session.flush()
    monkeypatch.setattr(principals, "recorded_branch", lambda uid: (True, branch))
    report = bootstrap.resolve_owners(session)
    assert [row["namespace"] for row in report["resolved"]] == ["orders"]
    assert session.get(SQLSecurityState, 1).pending is True
    session.get(SQLSecurityState, 1).pending = False
    assert bootstrap.resolve_owners(session)["resolved"] == []
    assert session.get(SQLSecurityState, 1).pending is False
    assert bootstrap.report_owners(session) == {"owned": 1, "resolvable": [], "unresolved": []}


def test_the_platform_row_of_a_deleted_workload_still_gives_its_branch(monkeypatch):
    job, branch = uuid4(), uuid4()
    row = principals.DirectoryUser.model_validate({
        "uid": str(job), "identity_type": "workload", "is_active": False, "job_uid": str(uuid4()),
        "code_repository_branch_uid": str(branch)})
    monkeypatch.setattr(principals.DirectoryUser, "get_by_uid", classmethod(lambda cls, value: row))
    assert principals.recorded_branch(job) == (True, branch)
    with pytest.raises(principals.PrincipalUnavailable):
        principals.caller_identity(job)  # The caller's own identity still needs an active User.

    def fail(cls, value):
        raise RuntimeError("down")

    monkeypatch.setattr(principals.DirectoryUser, "get_by_uid", classmethod(fail))
    with pytest.raises(principals.PrincipalUnavailable):
        principals.recorded_branch(job)


def test_a_user_the_platform_does_not_find_is_read_as_a_person(monkeypatch):
    """A migration Job cannot see people: the platform answers 404 for one. Every workload
    User of the Organization resolves by UID, so 404 is never a workload (#182)."""
    from mainsequence.client.exceptions import NotFoundError
    from mainsequence.client.utils import DoesNotExist

    for error in (DoesNotExist("No User matches the given query."),
                  NotFoundError.__new__(NotFoundError)):
        def missing(cls, value, error=error):
            raise error

        monkeypatch.setattr(principals.DirectoryUser, "get_by_uid", classmethod(missing))
        assert principals.recorded_branch(uuid4()) == (False, None)


def test_managers_of_a_deleted_creating_workload_are_read_by_uid(monkeypatch):
    listed, deleted, unknown = uuid4(), uuid4(), uuid4()
    rows = {str(listed): SimpleNamespace(uid=str(listed), identity_type="workload", managed_by_caller=True),
            str(deleted): SimpleNamespace(uid=str(deleted), identity_type="workload", managed_by_caller=True)}
    monkeypatch.setattr(principals.User, "iter_filter", classmethod(lambda cls, **kwargs: [rows[str(listed)]]))

    def by_uid(cls, value):
        if value not in rows:
            raise RuntimeError("not found")
        return rows[value]

    monkeypatch.setattr(principals.User, "get_by_uid", classmethod(by_uid))
    assert principals.workloads_managed_by_caller([listed, deleted, unknown]) == {listed, deleted}
