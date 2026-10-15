"""Deployment security compares the database with the plan; no drift means no writes.

Use a real disposable SQLite ORM transaction and a recording PostgreSQL
connection. No server/container is required by this focused contract test.
"""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import SQLSecurityState
from tests.permissions.test_incremental_security import (
    BASE,
    RecordingConnection,
    Result,
    access,
    matching,
)

PASSWORD = "ALTER ROLE \"login_a\" LOGIN VALID UNTIL 'infinity' PASSWORD :password"


@pytest.fixture
def security(monkeypatch):
    engine = create_engine("sqlite://")
    SQLSecurityState.__table__.create(engine)
    checks, updates = [], []
    connection = RecordingConnection(*matching(BASE))
    adapter = access()
    monkeypatch.setattr(adapter, "plan", lambda session: deepcopy(BASE))
    monkeypatch.setattr(adapter, "object_fingerprint", lambda connection: "objects")
    monkeypatch.setattr(adapter, "_owner_role_statements", lambda connection: [])
    monkeypatch.setattr(adapter, "refresh_policies", lambda session, **kwargs: checks.append("policies"))
    monkeypatch.setattr(adapter, "secure_routines", lambda *args: checks.append("routines"))
    monkeypatch.setattr(adapter, "logins_valid", lambda session: checks.append("logins") or True)
    expected = {**deepcopy(BASE), "objects": "objects", "credentials": adapter.credential_revision()}
    with Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest=deepcopy(expected)))
        session.commit()

        @event.listens_for(engine, "before_cursor_execute")
        def record(connection, cursor, statement, params, context, executemany):
            if statement.startswith("UPDATE sql_security_state"):
                updates.append(statement)

        proxy = SimpleNamespace(get=session.get, add=session.add, flush=session.flush,
                                connection=lambda: connection)
        yield SimpleNamespace(adapter=adapter, session=session, proxy=proxy, checks=checks,
                              updates=updates, connection=connection, expected=expected)
    engine.dispose()


def prices_select(connection):
    return next(row for row in connection.state
                if row.object_name == "prices" and row.privilege == "SELECT")


def test_unchanged_deployment_compares_without_writes(security):
    s = security
    for _ in range(2):
        s.adapter.initialize(s.proxy)
        s.session.commit()
    assert s.checks == ["logins", "routines", "policies"] * 2
    assert s.connection.changes() == s.updates == []
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


@pytest.mark.parametrize("damage", ["grant", "credentials", "pending", "unready", "legacy", "password"])
def test_drift_rotation_and_legacy_state_repair_then_converge(security, monkeypatch, damage):
    s = security
    state = s.session.get(SQLSecurityState, 1)
    removed = prices_select(s.connection)
    if damage == "grant":
        s.connection.state.remove(removed)
    elif damage == "credentials":
        state.manifest = {**state.manifest, "credentials": "old"}
    elif damage == "pending":
        state.pending = True
    elif damage == "unready":
        state.ready = False
    elif damage == "legacy":
        state.manifest = deepcopy(BASE)
    elif damage == "password":
        monkeypatch.setattr(s.adapter, "logins_valid", lambda session: False)
    s.session.commit()
    s.updates.clear()
    s.adapter.initialize(s.proxy)
    s.session.commit()
    if damage == "grant":
        # Only the drifted grant is restored; no password is set.
        assert s.connection.changes() == ['GRANT SELECT ON TABLE "public"."prices" TO "ns_r"']
        s.connection.state.append(removed)
    else:
        assert s.connection.changes() == [PASSWORD]
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
    monkeypatch.setattr(s.adapter, "logins_valid", lambda session: True)
    s.connection.statements.clear()
    s.updates.clear()
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert s.connection.changes() == s.updates == []


def test_failed_repair_does_not_checkpoint_success_and_retry_repairs(security, monkeypatch):
    s = security
    s.session.get(SQLSecurityState, 1).manifest = {**s.expected, "credentials": "old"}
    s.session.commit()

    def fail(*args, **kwargs):
        raise SQLExecutionError(code="injected_repair_failure")

    original = s.adapter._set_passwords
    monkeypatch.setattr(s.adapter, "_set_passwords", fail)
    with pytest.raises(SQLExecutionError):
        s.adapter.initialize(s.proxy)
    s.session.rollback()
    assert s.session.get(SQLSecurityState, 1).manifest["credentials"] == "old"
    monkeypatch.setattr(s.adapter, "_set_passwords", original)
    s.connection.statements.clear()
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert s.connection.changes() == [PASSWORD]
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


def test_outside_drift_is_left_to_the_next_deployment(security):
    s = security
    s.connection.state.remove(prices_select(s.connection))
    # A catalog change applies only what it changed.
    s.adapter.reconcile(s.proxy)
    s.session.commit()
    assert s.connection.changes() == []
    s.adapter.initialize(s.proxy)
    assert s.connection.changes() == ['GRANT SELECT ON TABLE "public"."prices" TO "ns_r"']


def test_fresh_login_failure_requires_repair_but_network_failure_fails_closed(security, monkeypatch):
    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    s = security
    monkeypatch.setattr(s.adapter, "logins_valid", PostgreSQLAccess.logins_valid.__get__(s.adapter))
    error = SimpleNamespace(sqlstate="28P01")

    class Failure(Exception):
        @property
        def sqlstate(self):
            return error.sqlstate

    def fail(*args):
        raise Failure()

    monkeypatch.setattr(adapter, "validate_login", fail)
    assert s.adapter.logins_valid(s.proxy) is False
    error.sqlstate = None
    with pytest.raises(SQLExecutionError) as failure:
        s.adapter.initialize(s.proxy)
    assert failure.value.code == "sql_identity_validation_unavailable"
    assert s.connection.changes() == s.updates == []


def test_busy_login_conservatively_sets_passwords(security, monkeypatch):
    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    s = security
    monkeypatch.setattr(s.adapter, "logins_valid", PostgreSQLAccess.logins_valid.__get__(s.adapter))

    class Busy(Exception):
        sqlstate = "53300"

    def busy(*args):
        raise Busy()

    monkeypatch.setattr(adapter, "validate_login", busy)
    s.adapter.initialize(s.proxy)
    assert s.connection.changes() == [PASSWORD]


def test_connection_authentication_error_without_sqlstate_requires_repair(security, monkeypatch):
    import psycopg

    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    s = security
    monkeypatch.setattr(s.adapter, "logins_valid", PostgreSQLAccess.logins_valid.__get__(s.adapter))

    def fail(*args):
        # libpq startup failures do not necessarily carry server SQLSTATE.
        raise psycopg.OperationalError("test-only connection failure")

    monkeypatch.setattr(adapter, "validate_login", fail)
    s.adapter.initialize(s.proxy)
    assert s.connection.changes() == [PASSWORD]


@pytest.mark.parametrize(("owner", "public", "changes"), [
    ("mt_owner", False, []),
    ("mt_owner", True, ['REVOKE ALL ON TABLE "public"."prices" FROM PUBLIC']),
    ("previous_owner", False, ['ALTER TABLE "public"."prices" OWNER TO mt_owner']),
])
def test_table_policies_are_read_in_one_query_and_only_repairs_are_written(owner, public, changes):
    connection = RecordingConnection()
    row = SimpleNamespace(schema_name="public", table_name="prices", login="api", relkind="r",
                          owner=owner, owned=True, public_grants=public, definer_trigger=False,
                          cascades=[["public", "orders", "c", "a"]])
    reads = []

    def inspect(statement, parameters=None):
        reads.append(str(statement))
        return Result(rows=[row])

    connection.execute = inspect
    table = SimpleNamespace(uid=uuid4(), physical_schema="public", physical_table_name="prices",
                            management_mode="platform_managed", table_contract={})
    assert access().inspect_tables(connection, [table]) == {
        table.uid: (True, {("public", "orders", "cascade", "no action")})
    }
    assert len(reads) == 1 and "_timescaledb_" in reads[0]
    assert connection.changes() == changes


@pytest.mark.parametrize(("current", "changes"), [
    (dict(attributes="[false, false, true, 8, false]", member=True, public_grantable=True,
          public_privileges=2, catalog_public=False), []),
    (dict(attributes=None, member=False, public_grantable=True, public_privileges=0, catalog_public=True), [
        'CREATE ROLE "mt_owner" NOLOGIN',
        'ALTER ROLE "mt_owner" NOCREATEROLE INHERIT CONNECTION LIMIT 8',
        'GRANT "mt_owner" TO "api"',
        'GRANT USAGE, CREATE ON SCHEMA public TO "mt_owner"',
        "REVOKE ALL ON SCHEMA metatables FROM PUBLIC",
    ]),
])
def test_owner_role_changes_only_what_differs(current, changes):
    row = SimpleNamespace(login="api", **current)
    connection = SimpleNamespace(execute=lambda *args: SimpleNamespace(one=lambda: row))
    assert access()._owner_role_statements(connection) == changes


@pytest.mark.parametrize("fails", [False, True])
def test_login_validation_opens_new_tls_connections_and_always_closes(monkeypatch, fails):
    import psycopg

    from metatables.api.backend.backends.adapters.postgresql_connection import validate_login

    opened, closed = [], []
    settings = SimpleNamespace(host="invalid.test", port=5432, database_name="test", ssl_mode="require",
                               tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None)

    def connect(**parameters):
        opened.append(parameters)

        def execute(*args, **kwargs):
            if fails:
                raise RuntimeError("test failure")

        return SimpleNamespace(execute=execute, close=lambda: closed.append(1))

    monkeypatch.setattr(psycopg, "connect", connect)
    for _ in range(2):
        if fails:
            with pytest.raises(RuntimeError):
                validate_login(settings, "test-user", "test-password")
        else:
            validate_login(settings, "test-user", "test-password")
    assert len(opened) == len(closed) == 2
    assert all(p["sslmode"] == "require" and p["connect_timeout"] == 5 for p in opened)


def test_failed_phase_timing_does_not_log_exception_material(caplog):
    from metatables.api.backend.operations.bootstrap_timing import bootstrap_phase

    with caplog.at_level("INFO", logger="metatables.bootstrap"), pytest.raises(RuntimeError), bootstrap_phase("test_phase"):
        raise RuntimeError("private-connection-material")
    assert "Bootstrap phase test_phase took" in caplog.text
    assert "status failed" in caplog.text
    assert "private-connection-material" not in caplog.text


def test_fresh_policy_change_applies_only_grant_difference_and_one_manifest_write(security, monkeypatch):
    from tests.permissions.test_incremental_security import grant

    s = security
    before = {**deepcopy(BASE), "privileges": [["ns_r", "public", "prices", True]]}
    desired = deepcopy(before)
    s.connection.state += [grant("ns_r", "TABLE", "public", "prices", privilege)
                           for privilege in ("INSERT", "UPDATE", "DELETE")]
    s.session.get(SQLSecurityState, 1).manifest = {**before, **{k: s.expected[k] for k in ("objects", "credentials")}}
    s.session.commit()
    s.updates.clear()
    monkeypatch.setattr(s.adapter, "plan", lambda session: deepcopy(desired))

    def inspect(session, **kwargs):
        s.checks.append("policies")
        desired["privileges"] = deepcopy(BASE["privileges"])

    monkeypatch.setattr(s.adapter, "refresh_policies", inspect)
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert s.connection.changes() == [
        'REVOKE ALL ON TABLE "public"."prices" FROM "ns_r"',
        'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"',
    ]
    assert len(s.updates) == 1
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
