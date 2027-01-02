"""PostgreSQL gives a new or changed caller its roles without planning anyone else's (#203).

Runs on a real SQLite catalog and a recording PostgreSQL connection: no server is needed.
The two statements that read and store the caller's part of the manifest are answered
here in Python, so only the PostgreSQL suite runs their SQL.
"""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import ADMINS, manifest_changes
from metatables.api.backend.backends.postgresql_access import (
    CALLER_MANIFEST,
    STORE_CALLER,
    PostgreSQLAccess,
)
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    SQLPrincipal,
    SQLSecurityState,
    SQLTablePolicy,
)
from tests.permissions.test_incremental_security import RecordingConnection

TEAM, OTHER_TEAM, BRANCH = UUID(int=1), UUID(int=2), UUID(int=3)
STORED = "SELECT manifest AS stored FROM sql_security_state"


class Database(RecordingConnection):
    """Also answers for the caller's part of the stored manifest, as the server does."""

    def __init__(self, catalog):
        super().__init__()
        self.catalog, self.sizes = catalog, []

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if sql not in (CALLER_MANIFEST, STORE_CALLER):
            return super().execute(statement, parameters)
        self.round_trips += 1
        self.sizes.append(len(json.dumps(parameters)))
        manifest = json.loads(self.catalog().execute(text(STORED)).scalar())
        logins = parameters["logins"]
        if sql == CALLER_MANIFEST:
            if "roles" not in manifest:
                return SimpleNamespace(first=lambda: None)
            roles = {name: value for name, value in manifest["roles"].items() if name in parameters["names"]}
            pairs = [pair for pair in manifest["memberships"] if pair[0] in logins]
            self.sizes.append(len(json.dumps([roles, pairs])))
            return SimpleNamespace(first=lambda: SimpleNamespace(roles=roles or None, memberships=pairs or None))
        manifest["roles"] |= json.loads(parameters["roles"])
        manifest["memberships"] = sorted([pair for pair in manifest["memberships"] if pair[0] not in logins]
                                         + json.loads(parameters["memberships"]))
        self.catalog().execute(text("UPDATE sql_security_state SET manifest = :manifest"),
                               {"manifest": json.dumps(manifest)})
        return None


class CatalogSession(Session):
    database = None

    def connection(self, *args, **kwargs):
        return self.database


@pytest.fixture
def runtime(tmp_path):
    """Builds a runtime with ``tables`` tables, each in a namespace bound to a Team and a branch."""
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    source = SimpleNamespace(uid=uuid4(), class_type="postgresql", storage_access_mode="read_write",
                             connection=SimpleNamespace(password="test-only", default_schema="public"))
    access = PostgreSQLAccess(SimpleNamespace(source=source, catalog=SimpleNamespace(lock=lambda session: None)))
    session = CatalogSession(engine, expire_on_commit=False)
    session.database = Database(lambda: Session.connection(session))
    selected = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, sql, *rest: selected.append(sql))

    def build(tables=2):
        with Session(engine) as setup:
            catalog = CatalogRepository(setup)
            for number in range(tables):
                namespace, _ = catalog.get_or_create_namespace(data_source_uid=source.uid, name=f"space_{number}")
                for kind, uid, role in (("team", TEAM, "data_viewer"), ("team", OTHER_TEAM, "editor"),
                                        ("branch", BRANCH, "data_writer")):
                    GrantRepository(setup).set_namespace_grant(
                        namespace_uid=namespace.uid, principal_kind=kind, principal_uid=uid, role=role)
                table = catalog.register_table(TableRegistration(
                    data_source_uid=source.uid, physical_table_name=f"table_{number}",
                    namespace_uid=namespace.uid, management_mode="external_registered",
                    schema_management_mode="external_registered", provisioning_status="active"))
                setup.add(SQLTablePolicy(table_uid=table.uid, schema_name="public",
                                         table_name=f"table_{number}", writable=True))
            setup.flush()
            setup.add(SQLSecurityState(id=1, ready=True, pending=False,
                                       manifest=json.loads(json.dumps(access.plan(setup)))))
            setup.commit()

    def plan():
        return json.loads(json.dumps(access.plan(session)))

    def stored():
        return json.loads(Session.connection(session).execute(text(STORED)).scalar())

    def admit(caller, **changes):
        """Admit under the catalog lock, with planning and reading the manifest refused."""
        def refuse(*args, **kwargs):
            raise AssertionError("a caller's admission plans and sweeps nothing else")

        real = access.plan, access.object_fingerprint
        access.plan = access.object_fingerprint = refuse
        session.database.statements.clear()
        session.database.sizes.clear()
        selected.clear()
        try:
            identity = access.admit(session, caller, write=False)
        finally:
            access.plan, access.object_fingerprint = real
        assert not [sql for sql in selected if "manifest" in sql and sql.startswith("SELECT") and sql != STORED]
        return identity

    yield SimpleNamespace(access=access, session=session, database=session.database, build=build,
                          plan=plan, stored=stored, admit=admit)
    session.close()
    engine.dispose()


def person(*teams, admin=False, uid=None):
    return TrustedActorFacts(user_uid=uid or uuid4(), user_active=True, active_team_uids=frozenset(teams),
                             is_admin=admin, check_workload=lambda: False)


def workload(branch):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(),
                             check_workload=lambda: True, check_branch=lambda required=False: branch)


NEW_BRANCH = UUID(int=4)


@pytest.mark.parametrize(("caller", "groups"), [
    (person(), []), (person(TEAM), [("team", TEAM)]),
    (person(TEAM, OTHER_TEAM), [("team", TEAM), ("team", OTHER_TEAM)]),
    (person(admin=True), [("admins", ADMINS)]), (workload(BRANCH), [("branch", BRANCH)]),
    (workload(NEW_BRANCH), [("branch", NEW_BRANCH)]),
], ids=["person", "team", "teams", "admin", "bound-branch", "new-branch"])
def test_a_new_caller_gets_exactly_what_the_whole_plan_would_give_it(runtime, caller, groups):
    runtime.build()
    before = runtime.stored()
    assert before["privileges"] and before["memberships"]
    identity = runtime.admit(caller)
    role = runtime.access.role
    assert identity.role == role("login", caller.user_uid)
    for write in (False, True):
        login = role("login", caller.user_uid, write)
        assert {parent for member, parent in runtime.stored()["memberships"] if member == login} == {
            role(kind, uid, write) for kind, uid in [("user", caller.user_uid), *groups]}
    planned = runtime.plan()
    assert runtime.stored() == planned
    whole = RecordingConnection()
    runtime.access.apply(SimpleNamespace(connection=lambda: whole), planned, before, full=False)
    assert runtime.database.changes() == whole.changes()
    # No grant of a table was touched: its Team's, branch's and admins' roles already have them.
    assert not [sql for sql in runtime.database.changes() if " ON TABLE " in sql]
    assert not runtime.session.get(SQLSecurityState, 1).pending


def test_a_new_callers_admission_does_not_grow_with_the_runtime(runtime):
    def cost(tables, callers):
        runtime.build(tables)
        for _ in range(callers):
            runtime.admit(person(TEAM))
        trips = runtime.database.round_trips
        runtime.admit(person(TEAM))
        cost = runtime.database.round_trips - trips, tuple(runtime.database.sizes)
        runtime.session.rollback()
        for table in reversed(Base.metadata.sorted_tables):
            runtime.session.execute(table.delete())
        runtime.session.commit()
        runtime.session.expunge_all()
        return cost

    assert cost(1, 0) == cost(25, 12)


def test_a_changed_callers_logins_change_only_the_memberships_that_differ(runtime):
    runtime.build()
    caller = person(TEAM)
    runtime.admit(caller)
    runtime.session.commit()
    runtime.admit(person(OTHER_TEAM, uid=caller.user_uid))
    role = runtime.access.role
    login = [role("login", caller.user_uid, write) for write in (False, True)]
    assert sorted(runtime.database.changes()) == sorted(
        [f'REVOKE "{role("team", TEAM, write)}" FROM "{login[write]}"' for write in (False, True)]
        + [f'GRANT "{role("team", OTHER_TEAM, write)}" TO "{login[write]}"' for write in (False, True)])
    assert runtime.stored() == runtime.plan()


def test_a_removed_admin_loses_the_admins_role_at_once(runtime):
    runtime.build()
    caller = person(admin=True)
    runtime.admit(caller)
    runtime.session.commit()
    runtime.admit(person(uid=caller.user_uid))
    assert sorted(runtime.database.changes()) == sorted(
        f'REVOKE "{runtime.access.role("admins", ADMINS, write)}" FROM '
        f'"{runtime.access.role("login", caller.user_uid, write)}"' for write in (False, True))
    assert runtime.stored() == runtime.plan()


def test_a_team_only_this_caller_was_in_is_retired_by_the_next_whole_plan(runtime):
    runtime.build()
    unbound = uuid4()
    caller = person(unbound)
    runtime.admit(caller)
    runtime.session.commit()
    runtime.admit(person(uid=caller.user_uid))
    changes = manifest_changes(runtime.stored(), runtime.access.plan(runtime.session))
    assert changes.retired == {runtime.access.role("team", unbound, write) for write in (False, True)}
    assert not changes.reset and not changes.revoke_memberships and not changes.grant_memberships


def test_facts_that_change_no_role_store_no_manifest(runtime):
    runtime.build()
    caller = person(TEAM)
    runtime.admit(caller)
    row = runtime.session.scalar(select(SQLPrincipal))
    row.credential_revision = "rotated"
    runtime.session.commit()
    runtime.admit(caller)
    assert runtime.database.changes() == [] and STORE_CALLER not in runtime.database.statements
    assert runtime.session.get(SQLPrincipal, caller.user_uid).credential_revision != "rotated"


@pytest.mark.parametrize("cause", ["pending", "incomplete"])
def test_a_pending_change_or_an_incomplete_manifest_takes_the_whole_plan(runtime, monkeypatch, cause):
    runtime.build()
    state = runtime.session.get(SQLSecurityState, 1)
    if cause == "pending":
        state.pending = True
    else:
        state.manifest = {}
    runtime.session.commit()
    runtime.session.expunge_all()
    monkeypatch.setattr(runtime.access, "object_fingerprint", lambda connection: "objects")
    monkeypatch.setattr(runtime.access, "secure_routines", lambda *args: None)
    caller = person(TEAM)
    runtime.access.admit(runtime.session, caller, write=False)
    runtime.session.commit()
    stored, planned = runtime.stored(), runtime.plan()
    assert {key: stored[key] for key in planned} == planned
    assert runtime.access.role("login", caller.user_uid) in stored["roles"]
    assert not runtime.session.get(SQLSecurityState, 1).pending
