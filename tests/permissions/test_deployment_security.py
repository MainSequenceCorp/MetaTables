"""Deployment security checks stay fresh; unchanged evidence has no writes.

Use a real disposable SQLite ORM transaction and a recording PostgreSQL
connection. No server/container is required by this focused contract test.
"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.persistence.models import SQLSecurityState
from tests.permissions.test_incremental_security import BASE, RecordingConnection, access


@pytest.fixture
def security(monkeypatch):
    engine = create_engine("sqlite://")
    SQLSecurityState.__table__.create(engine)
    native, checks, updates = {"value": "clean"}, [], []
    connection = RecordingConnection()
    adapter = access()
    monkeypatch.setattr(adapter, "plan", lambda session: deepcopy(BASE))
    monkeypatch.setattr(adapter, "security_fingerprint", lambda session: native["value"])
    monkeypatch.setattr(adapter, "object_fingerprint", lambda connection: "objects")
    monkeypatch.setattr(adapter, "refresh_policies", lambda session, **kwargs: checks.append("policies"))
    monkeypatch.setattr(adapter, "secure_routines", lambda *args: checks.append("routines"))
    monkeypatch.setattr(adapter, "logins_valid", lambda session: checks.append("logins") or True)
    expected = {**deepcopy(BASE), "objects": "objects", "native": "clean",
                "credentials": adapter.credential_revision()}
    with Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest=deepcopy(expected)))
        session.commit()

        @event.listens_for(engine, "before_cursor_execute")
        def record(connection, cursor, statement, params, context, executemany):
            if statement.startswith("UPDATE sql_security_state"):
                updates.append(statement)

        proxy = SimpleNamespace(get=session.get, add=session.add, flush=session.flush,
                                connection=lambda: connection)
        yield SimpleNamespace(adapter=adapter, session=session, proxy=proxy, native=native,
                              checks=checks, updates=updates, connection=connection, expected=expected)
    engine.dispose()


def test_unchanged_deployment_validates_without_native_or_catalog_writes(security):
    s = security
    for _ in range(2):
        s.adapter.initialize(s.proxy)
        s.session.commit()
    assert s.checks == ["logins", "policies", "logins", "policies"]
    assert s.connection.changes() == s.updates == []
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


@pytest.mark.parametrize("damage", ["native", "credentials", "pending", "unready", "legacy", "password"])
def test_drift_rotation_and_legacy_state_force_repair_then_converge(security, monkeypatch, damage):
    s = security
    state = s.session.get(SQLSecurityState, 1)
    if damage == "native":
        s.native["value"] = "outside-grant-drift"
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
    original = s.adapter.apply

    def repair(session, desired, previous, *, full):
        assert full
        original(session, desired, previous, full=full)
        s.native["value"] = "clean"

    monkeypatch.setattr(s.adapter, "apply", repair)
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert "routines" in s.checks
    assert s.connection.changes()
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
    monkeypatch.setattr(s.adapter, "apply", original)
    monkeypatch.setattr(s.adapter, "logins_valid", lambda session: True)
    s.connection.statements.clear()
    s.updates.clear()
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert s.connection.changes() == s.updates == []


def test_failed_repair_does_not_checkpoint_success_and_retry_repairs(security, monkeypatch):
    s = security
    s.native["value"] = "drift"
    original = s.adapter.apply

    def fail(*args, **kwargs):
        raise SQLExecutionError(code="injected_repair_failure")

    monkeypatch.setattr(s.adapter, "apply", fail)
    with pytest.raises(SQLExecutionError):
        s.adapter.initialize(s.proxy)
    s.session.rollback()
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
    monkeypatch.setattr(s.adapter, "apply", original)
    s.connection.statements.clear()
    s.adapter.initialize(s.proxy)
    s.session.commit()
    assert s.connection.changes()


def test_incremental_reconciliation_does_not_bless_outside_drift(security):
    s = security
    s.native["value"] = "outside-drift"
    s.adapter.reconcile(s.proxy)
    s.session.commit()
    assert s.session.get(SQLSecurityState, 1).manifest["native"] == "clean"
    s.adapter.initialize(s.proxy)
    assert s.connection.changes()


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


def test_busy_login_conservatively_uses_existing_repair(security, monkeypatch):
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
    assert s.connection.changes()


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
    assert s.connection.changes()


@pytest.mark.parametrize(("owner", "public", "changes"), [
    ("mt_owner", False, []),
    ("mt_owner", True, ['REVOKE ALL ON TABLE "public"."prices" FROM PUBLIC']),
    ("previous_owner", False, ['ALTER TABLE "public"."prices" OWNER TO mt_owner']),
])
def test_fresh_table_checks_write_only_changed_owner_or_public_grants(security, monkeypatch, owner, public, changes):
    from tests.permissions.test_incremental_security import Result

    s = security
    row = SimpleNamespace(oid=42, relkind="r", owned=True, owner=owner, public_grants=public)
    inspections = []

    def inspect(statement, parameters):
        inspections.append(str(statement))
        return Result(rows=[row] if "FROM pg_class WHERE" in str(statement) else [])

    monkeypatch.setattr(s.connection, "execute", inspect)
    table = SimpleNamespace(physical_schema="public", physical_table_name="prices",
                            management_mode="platform_managed")
    assert s.adapter.validate_table(s.connection, table) is True
    assert len(inspections) == 2  # Fresh relation/owner/ACL and trigger checks.
    assert s.connection.changes() == changes


def test_native_snapshot_reads_all_security_surfaces_in_one_query(security, monkeypatch):
    import json

    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess
    from tests.permissions.test_incremental_security import Result

    s = security
    calls = []

    def query(statement, parameters):
        calls.append((str(statement), parameters))
        return Result("fresh-native-checksum")

    monkeypatch.setattr(s.connection, "execute", query)
    assert PostgreSQLAccess.security_fingerprint(s.adapter, s.proxy) == "fresh-native-checksum"
    [(sql, parameters)] = calls
    for catalog in ("pg_roles", "pg_auth_members", "pg_namespace", "pg_class", "pg_attribute",
                    "pg_proc", "pg_default_acl", "pg_database", "pg_policy"):
        assert catalog in sql
    assert set(BASE["roles"]) <= set(parameters["roles"])
    assert {"public", "metatables"} <= set(parameters["schemas"])
    assert ["public", "prices"] in json.loads(parameters["relations"])
    assert "pg_authid" not in sql and "test-only" not in sql
    assert not s.connection.changes()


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
    s = security
    before = {**deepcopy(BASE), "privileges": [["ns_r", "public", "prices", True]]}
    desired = deepcopy(before)
    s.session.get(SQLSecurityState, 1).manifest = {**before, **{k: s.expected[k] for k in ("objects", "native", "credentials")}}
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
        'GRANT USAGE ON SCHEMA "public" TO "' + s.adapter.role("invoker", "routines") + '"',
        'GRANT USAGE ON SCHEMA "public" TO "ns_r"',
        'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"',
    ]
    assert len(s.updates) == 1
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
