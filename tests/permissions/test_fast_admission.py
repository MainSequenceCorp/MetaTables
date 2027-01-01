"""A PostgreSQL admission takes its guard and reads its rows in one round trip (MetaTables #115)."""

from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from metatables.api.backend.backends.access import DatabaseAccess
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess
from metatables.api.backend.domain.permission_rules import TrustedActorFacts


class ReconcilingPath(Exception):
    """The exclusive lock of the reconciling admission was asked for."""


class Session:
    """A catalog session recording what an admission sends."""

    new = dirty = deleted = ()

    def __init__(self, row):
        self.row, self.sent = row, []

    def execute(self, statement, parameters=None):
        self.sent.append((str(statement), parameters))
        return SimpleNamespace(first=lambda: self.row)

    def get(self, *args, **kwargs):
        raise AssertionError("a fast admission reads no row of its own")

    def expire_all(self):
        pass

    def flush(self):
        pass

    def rollback(self):
        pass


def reconciling(session):
    raise ReconcilingPath()


@pytest.fixture
def access():
    source = SimpleNamespace(uid=uuid4(), class_type="postgresql", storage_access_mode="read_write",
                             connection=SimpleNamespace(password="owner-password"))
    return PostgreSQLAccess(SimpleNamespace(source=source, catalog=SimpleNamespace(lock=reconciling)))


def actor(**facts):
    return TrustedActorFacts(user_uid=uuid4(), user_active=True, active_team_uids=frozenset(), **facts)


def row(access, caller, **changes):
    """What the guard returns for a caller whose stored facts match the request's."""
    revision = sha256(access.password(access.role("login", caller.user_uid, True)).encode()).hexdigest()
    values = dict(ready=True, pending=False, user_uid=caller.user_uid, teams=[], is_admin=False,
                  credential_revision=revision, branch_uid=None, lock_seconds=0)
    return SimpleNamespace(**{**values, **changes})


def test_a_known_caller_is_admitted_in_one_statement(access):
    caller = actor()
    session = Session(row(access, caller))
    identity = access.admit_committed(session, caller, write=False)
    (statement, parameters), = session.sent
    # The lock timeout, the shared guard, then the rows read once the guard is held.
    assert [part.split()[0:2] for part in statement.split("; ")] == [
        ["SET", "LOCAL"], ["SELECT", "id"], ["SELECT", "s.ready,"]]
    assert "FOR SHARE" in statement.split("; ")[1] and "FOR SHARE" not in statement.split("; ")[2]
    # How long the guard took comes back with the rows, not from a statement of its own (#207).
    assert "clock_timestamp() - statement_timestamp()" in statement.split("; ")[2]
    assert parameters == {"user_uid": str(caller.user_uid)}
    assert identity.role == access.role("login", caller.user_uid)
    # The permission manifest names every role and table of the runtime: the database's
    # roles enforce access, so an admission never reads it (#203).
    assert "manifest" not in statement and identity.readable is None and identity.writable is None


@pytest.mark.parametrize(("answer", "readable"), [(True, True), (False, False), (None, False)])
def test_the_database_answers_whether_a_caller_may_read_a_table(access, answer, readable):
    """One statement, where the table's policy was read before (#203); None is a table that
    has no policy or no longer exists."""
    sent = []

    def execute(statement, parameters):
        sent.append((str(statement), parameters))
        return SimpleNamespace(scalar=lambda: answer)

    table = uuid4()
    assert access.may_read(SimpleNamespace(execute=execute), SimpleNamespace(role="mt_caller"), table) is readable
    (statement, parameters), = sent
    assert "has_table_privilege" in statement
    assert parameters == {"role": "mt_caller", "table_uid": str(table)}


@pytest.mark.parametrize("changes", [
    dict(user_uid=None), dict(pending=True), dict(teams=[str(uuid4())]),
    dict(is_admin=True), dict(credential_revision="rotated"),
])
def test_a_caller_whose_facts_changed_takes_the_reconciling_admission(access, changes):
    caller = actor()
    session = Session(row(access, caller, **changes))
    with pytest.raises(ReconcilingPath):
        access.admit_committed(session, caller, write=False)
    assert len(session.sent) == 1


def test_a_newly_known_branch_takes_the_reconciling_admission_and_a_stored_one_is_kept(access):
    """A workload's branch is stored once known (ADR 0029). A pod that has not seen a branch
    binding yet answers no branch, and must not take the login's branch role away."""
    branch = uuid4()
    caller = actor(check_branch=lambda required=False: branch)
    session = Session(row(access, caller))
    with pytest.raises(ReconcilingPath):
        access.admit_committed(session, caller, write=False)
    unaware = actor()
    identity = access.admit_committed(Session(row(access, unaware, branch_uid=branch)), unaware, write=False)
    assert identity.role == access.role("login", unaware.user_uid)


def test_a_database_without_its_security_state_refuses_admission(access):
    for missing in (None, SimpleNamespace(ready=False, pending=True, user_uid=None, lock_seconds=0)):
        with pytest.raises(SQLExecutionError) as refused:
            access.admit_committed(Session(missing), actor(), write=False)
        assert refused.value.code == "sql_security_not_initialized"


def test_other_engines_take_their_own_guard_and_read_their_rows():
    locked = []
    access = DatabaseAccess(SimpleNamespace(source=None, catalog=SimpleNamespace(
        lock_shared=lambda session, write=False: locked.append((session, write)))))
    assert access.guard_shared("session", actor(), write=True) is None
    assert locked == [("session", True)]


def test_a_workloads_teams_never_reach_its_login(access):
    """A workload in a bound Team is admitted with no Team (#182); a person is not."""
    team, uid = uuid4(), uuid4()
    job = TrustedActorFacts(user_uid=uid, user_active=True, active_team_uids=frozenset({team}),
                            check_workload=lambda: True)
    access.admit_committed(Session(row(access, job)), job, write=False)
    person = TrustedActorFacts(user_uid=uid, user_active=True, active_team_uids=frozenset({team}),
                               check_workload=lambda: False)
    with pytest.raises(ReconcilingPath):
        access.admit_committed(Session(row(access, person)), person, write=False)
