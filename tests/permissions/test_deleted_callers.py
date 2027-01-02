"""The hosted security check forgets deleted callers and drops the roles they leave (#204).

Runs on a real SQLite catalog with a recording access facet: no server is needed, so the
engines' own DROP statements are only compared here, never executed.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import DatabaseAccess
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.hosted_access import MYSQL_DEFINERS, MSSQLAccess, MySQLAccess
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.integrations import platform_principals as principals
from metatables.api.backend.operations.security_check import run_security_check
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    GrantAudit,
    Namespace,
    SQLPrincipal,
    SQLSecurityState,
    SQLTablePolicy,
)
from tests.permissions.test_incremental_security import Result
from tests.permissions.test_incremental_security import access as postgresql_access


class Server(DatabaseAccess):
    """A database server: the roles that exist in it, and those an object depends on."""

    def __init__(self, source):
        super().__init__(SimpleNamespace(source=source, catalog=SimpleNamespace(lock=lambda session: None)))
        self.existing, self.needed, self.asked, self.failure = set(), set(), set(), None

    def check(self, session, *, revisions=None):
        self.reconcile(session)
        if self.failure == "check":
            raise SQLExecutionError(code="sql_principal_permission_drift")

    def apply(self, session, desired, previous, *, full=True):
        self.existing |= set(desired["roles"])

    def drop_roles(self, connection, names):
        if self.failure == "drop":
            raise RuntimeError("the server went away")
        self.asked |= set(names)
        present = self.existing & set(names)
        self.existing -= present - self.needed
        return sorted(present - self.needed), sorted(present & self.needed)

    def roles_of(self, kind, uid):
        return {self.role(kind, uid, write) for write in (False, True)}


@pytest.fixture
def runtime(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    server = Server(SimpleNamespace(uid=uuid4(), storage_access_mode="read_write"))
    branch, bound, alive, gone = (uuid4() for _ in range(4))
    with Session(engine, expire_on_commit=False) as session:
        catalog = CatalogRepository(session)
        orders, _ = catalog.get_or_create_namespace(data_source_uid=server.source.uid, name="orders")
        table = catalog.register_table(TableRegistration(
            data_source_uid=server.source.uid, physical_table_name="orders", namespace_uid=orders.uid,
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active"))
        session.add(SQLTablePolicy(table_uid=table.uid, schema_name="public", table_name="orders", writable=True))
        for kind, uid in (("branch", branch), ("user", bound)):
            GrantRepository(session).set_namespace_grant(
                namespace_uid=orders.uid, principal_kind=kind, principal_uid=uid, role="data_viewer")
        session.add_all([SQLPrincipal(user_uid=uid, teams=[], is_admin=False, credential_revision="1", branch_uid=branch)
                         for uid in (bound, alive, gone)])
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest={}))
        session.flush()
        server.reconcile(session)
        session.commit()

    def check(deleted=(), **options):
        def ask(uid):
            if uid in options.get("failing", ()):
                raise principals.PrincipalUnavailable("down")
            return uid in deleted

        with Session(engine) as session:
            return run_security_check(session, server, trigger="schedule", caller_deleted=ask)

    def stored():
        with Session(engine) as session:
            return set(session.scalars(select(SQLPrincipal.user_uid))), session.get(SQLSecurityState, 1).manifest

    yield SimpleNamespace(engine=engine, server=server, check=check, stored=stored, orders=orders.uid,
                          branch=branch, bound=bound, alive=alive, gone=gone)
    engine.dispose()


def test_a_deleted_workload_loses_its_row_and_its_roles(runtime):
    r, roles = runtime, runtime.server.roles_of
    record = r.check(deleted={r.gone})
    callers, manifest = r.stored()
    assert callers == {r.bound, r.alive}
    assert not r.server.existing & (roles("login", r.gone) | roles("user", r.gone))
    # Everyone else's roles stay, the branch's that the deleted workload was in included.
    for kind, uid in (("login", r.alive), ("user", r.alive), ("branch", r.branch), ("namespace", r.orders)):
        assert roles(kind, uid) <= r.server.existing
    assert "retired_roles" not in manifest and set(manifest["roles"]) <= r.server.existing
    assert record["callers"] == {"stored": 2, "forgotten": [str(r.gone)], "unchecked": 0}
    assert record["retired_roles"] == {"dropped": 4, "kept": []} and record["outcome"] == "repaired"
    with Session(r.engine) as session:
        assert session.get(SQLSecurityState, 1).last_check == record


def test_a_role_that_a_binding_still_names_stays(runtime):
    """Bindings that name a deleted User are not the check's to remove (#190)."""
    r = runtime
    r.check(deleted={r.bound})
    assert not r.server.existing & r.server.roles_of("login", r.bound)
    assert r.server.roles_of("user", r.bound) <= r.server.existing


def test_nothing_is_dropped_when_nobody_was_deleted(runtime):
    r = runtime
    before = r.stored(), set(r.server.existing)
    record = r.check()
    assert (r.stored(), r.server.existing) == before
    assert record["outcome"] == "passed" and record["retired_roles"] == {"dropped": 0, "kept": []}


def test_a_failed_lookup_removes_nobody_and_never_holds_up_the_others(runtime):
    r = runtime
    order = sorted((r.bound, r.alive, r.gone), key=str)
    record = r.check(deleted=set(order), failing={order[1]})
    assert r.stored()[0] == {order[1]}
    assert record["callers"] == {"stored": 1, "forgotten": [str(order[0]), str(order[2])], "unchecked": 1}


def test_a_platform_that_is_down_ends_the_questions(runtime):
    r = runtime
    with Session(r.engine) as session:
        session.add_all([SQLPrincipal(user_uid=uuid4(), teams=[], is_admin=False, credential_revision="1")
                         for _ in range(5)])
        session.commit()
    callers, asked = r.stored()[0], []

    def down(uid):
        asked.append(uid)
        raise principals.PrincipalUnavailable("down")

    with Session(r.engine) as session:
        record = run_security_check(session, r.server, trigger="schedule", caller_deleted=down)
    assert len(asked) == 3 and r.stored()[0] == callers
    assert record["callers"] == {"stored": 8, "forgotten": [], "unchecked": 8}
    assert record["outcome"] == "passed"


def test_a_failed_check_forgets_nobody(runtime):
    r = runtime
    before = r.stored()
    r.server.failure = "check"
    with pytest.raises(SQLExecutionError):
        r.check(deleted={r.gone})
    assert r.stored() == before and r.server.roles_of("login", r.gone) <= r.server.existing


def test_a_role_an_object_depends_on_is_kept_recorded_and_tried_again(runtime):
    r = runtime
    kept = r.server.role("login", r.gone, True)
    r.server.needed = {kept}
    record = r.check(deleted={r.gone})
    assert record["retired_roles"] == {"dropped": 3, "kept": [kept]}
    assert r.stored()[1]["retired_roles"] == [kept]
    r.server.needed = set()
    assert r.check()["retired_roles"] == {"dropped": 1, "kept": []}
    assert "retired_roles" not in r.stored()[1] and kept not in r.server.existing


def test_a_failed_drop_never_fails_the_check_and_is_tried_again(runtime):
    r = runtime
    r.server.failure = "drop"
    record = r.check(deleted={r.gone})
    assert record["outcome"] == "passed"
    assert record["retired_roles"] == {"dropped": 0, "kept": [], "error": "RuntimeError"}
    assert set(r.stored()[1]["retired_roles"]) == r.server.roles_of("login", r.gone) | r.server.roles_of("user", r.gone)
    r.server.failure = None
    assert r.check()["retired_roles"] == {"dropped": 4, "kept": []}


def test_roles_that_left_the_plan_before_are_found_by_name_and_never_by_prefix(runtime):
    """Before #204 a role that left the plan was recorded nowhere. The access history names
    whom it belonged to; another runtime on the same server names its roles alike."""
    r = runtime
    team, dropped_namespace, unshared = uuid4(), uuid4(), uuid4()
    with Session(r.engine) as session:
        grants = GrantRepository(session)
        grants.set_namespace_grant(namespace_uid=r.orders, principal_kind="team", principal_uid=team, role="data_viewer")
        grants.revoke_namespace_grant(namespace_uid=r.orders, principal_kind="team", principal_uid=team)
        session.add(Namespace(uid=dropped_namespace, data_source_uid=r.server.source.uid, name="dropped"))
        session.flush()
        grants.set_namespace_grant(namespace_uid=dropped_namespace, principal_kind="user", principal_uid=r.alive,
                                   role="data_viewer")
        grants.revoke_namespace_grant(namespace_uid=dropped_namespace, principal_kind="user", principal_uid=r.alive)
        session.delete(session.get(Namespace, dropped_namespace))
        # A namespace nobody was given a role on is named only by the tables it held.
        table = session.scalar(select(SQLTablePolicy.table_uid))
        session.add(Namespace(uid=unshared, data_source_uid=r.server.source.uid, name="unshared"))
        session.flush()
        # Until ADR 0042 the history recorded each table that joined or left a namespace.
        session.add(GrantAudit(target_kind="table", target_uid=table, principal_kind="ns", principal_uid=unshared,
                               previous_access="manual", new_access=None, reason="namespace_removed"))
        session.delete(session.get(Namespace, unshared))
        session.commit()
    left = set().union(r.server.roles_of("team", team), r.server.roles_of("namespace", dropped_namespace),
                       r.server.roles_of("namespace", unshared))
    foreign = Server(SimpleNamespace(uid=uuid4())).roles_of("user", r.alive)
    r.server.existing |= left | foreign
    assert r.check()["retired_roles"] == {"dropped": 6, "kept": []}
    assert not r.server.existing & left and foreign <= r.server.existing
    assert not r.server.asked & (foreign | set(r.stored()[1]["roles"]))


def test_a_caller_that_comes_back_has_its_roles_again(runtime):
    r = runtime
    r.check(deleted={r.gone})
    with Session(r.engine) as session:
        session.add(SQLPrincipal(user_uid=r.gone, teams=[], is_admin=False, credential_revision="2"))
        session.flush()
        r.server.reconcile(session)
        session.commit()
    assert r.server.roles_of("login", r.gone) <= r.server.existing
    assert r.check()["retired_roles"] == {"dropped": 0, "kept": []}
    assert r.server.roles_of("login", r.gone) <= r.server.existing


def test_a_check_without_a_platform_answer_forgets_and_drops_nothing(runtime):
    """Local, and any caller that passes no lookup: a check as before."""
    r = runtime
    with Session(r.engine) as session:
        record = run_security_check(session, r.server, trigger="admin")
    assert "callers" not in record and "retired_roles" not in record and not r.server.asked


def test_only_an_inactive_user_counts_as_deleted(monkeypatch):
    from mainsequence.client.utils import DoesNotExist

    uid = uuid4()

    def answer(result):
        def get_by_uid(cls, value):
            if isinstance(result, Exception):
                raise result
            return principals.DirectoryUser.model_validate(
                {"uid": str(uid), "identity_type": "workload", "is_active": result})
        monkeypatch.setattr(principals.DirectoryUser, "get_by_uid", classmethod(get_by_uid))
        return principals.caller_deleted(uid)

    assert answer(False) is True
    assert answer(True) is False
    # The platform says the same of a person the Job's identity cannot see.
    assert answer(DoesNotExist("No User matches the given query.")) is False
    with pytest.raises(principals.PrincipalUnavailable):
        answer(RuntimeError("down"))


def test_postgresql_drops_only_roles_no_object_needs():
    sent = []
    rows = [SimpleNamespace(rolname="mt_a", needed=False), SimpleNamespace(rolname="mt_b", needed=True),
            SimpleNamespace(rolname="mt_c", needed=False)]
    connection = SimpleNamespace(info={}, exec_driver_sql=sent.append, execute=lambda statement, parameters: Result(rows=rows))
    assert postgresql_access().drop_roles(connection, ["mt_a", "mt_b", "mt_c", "mt_missing"]) == (
        ["mt_a", "mt_c"], ["mt_b"])
    assert sent == ['DROP ROLE "mt_a";\nDROP ROLE "mt_c"']


class MySQL:
    """A MySQL server's accounts: DROP leaves a note for a missing one and refuses a definer.
    ``visible`` definers are those information_schema shows this login."""

    def __init__(self, accounts, definers=(), visible=()):
        self.accounts, self.definers, self.statements, self.notes = set(accounts), set(definers), [], []
        self.visible = visible

    def exec_driver_sql(self, statement, execution_options=None):
        if statement == "SHOW WARNINGS":
            return Result(rows=self.notes)
        if statement == MYSQL_DEFINERS:
            return SimpleNamespace(scalars=lambda: [f"{name}@%" for name in self.visible])
        self.statements.append(statement)
        name = statement.split("`")[1]
        if statement.startswith("DROP USER"):
            if name in self.definers:
                raise OperationalError(statement, None, Exception("referenced as a definer"))
            self.notes = [] if name in self.accounts else [("Note", 3162, "does not exist")]
            self.accounts.discard(name)
        elif statement.startswith("CREATE ROLE"):
            self.accounts.add(name)
        elif name not in self.accounts:
            raise OperationalError(statement, None, Exception("Can't revoke all privileges"))
        return Result()

    def execute(self, statement, parameters=None):
        return Result()

    @contextmanager
    def session(self):
        yield self

    def access(self):
        connection = SimpleNamespace(execution_options=lambda **options: self.session())
        engine = SimpleNamespace(connect=lambda: connection, dispose=lambda: None)
        return MySQLAccess(SimpleNamespace(source=SimpleNamespace(uid=uuid4()), catalog=SimpleNamespace(
            open_engine=lambda source, resources: engine)))


def test_mysql_never_tries_to_drop_a_definer_it_can_see():
    """MySQL drops a definer with only a warning when the login may leave its view without one."""
    server = MySQL({"mt_a", "mt_view"}, visible={"mt_view"})
    assert server.access().drop_roles(None, ["mt_a", "mt_view"]) == (["mt_a"], ["mt_view"])
    assert server.accounts == {"mt_view"}


def test_mysql_drops_each_account_on_its_own():
    server = MySQL({"mt_a", "mt_b", "mt_c"}, definers={"mt_b"})
    assert server.access().drop_roles(None, ["mt_a", "mt_b", "mt_c", "mt_missing"]) == (["mt_a", "mt_c"], ["mt_b"])
    assert server.accounts == {"mt_b"}


def test_mysql_still_applies_grants_after_a_drop_it_could_not_record():
    """DROP USER commits at once. If the check then stops before it stores the manifest,
    a REVOKE from the missing account must not keep caller SQL closed."""
    server = MySQL(set())
    server.access().apply(None, {"roles": {}, "memberships": [], "privileges": [], "retired_roles": ["mt_gone"]}, {})
    assert [statement.split(" `")[0] for statement in server.statements] == [
        "CREATE ROLE IF NOT EXISTS", "REVOKE ALL PRIVILEGES, GRANT OPTION FROM"]


def test_sql_server_drops_the_user_before_its_login_and_keeps_an_owner():
    sent = []

    def exec_driver_sql(statement):
        if statement.startswith("SELECT"):
            return [("mt_login", "S "), ("mt_login", "L"), ("mt_role", "R "), ("mt_owner", "R "), ("mt_foreign", "R "),
                    ("mt_connected", "S "), ("mt_connected", "L")]
        if statement == "DROP LOGIN [mt_connected]":
            raise OperationalError(statement, None, Exception("the user is currently logged in"))
        sent.append(statement)

    @contextmanager
    def begin_nested():
        before = len(sent)
        try:
            yield
        except OperationalError:
            del sent[before:]
            raise

    connection = SimpleNamespace(
        exec_driver_sql=exec_driver_sql, begin_nested=begin_nested,
        execute=lambda statement, parameters: Result(rows=[1] if parameters["name"] == "mt_owner" else []))
    access = MSSQLAccess(SimpleNamespace(source=None))
    assert access.drop_roles(connection, ["mt_connected", "mt_login", "mt_missing", "mt_owner", "mt_role"]) == (
        ["mt_login", "mt_role"], ["mt_connected", "mt_owner"])
    assert sent == ["DROP USER [mt_login]", "DROP LOGIN [mt_login]", "DROP ROLE [mt_role]"]
