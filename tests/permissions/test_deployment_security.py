"""Deployment setup does only what a new release needs; the daily check repairs the rest (ADR 0023).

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
REVISIONS = ["0016_table_namespaces"]
GRANT = 'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"'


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
    expected = {**deepcopy(BASE), "objects": "objects", "credentials": adapter.credential_revision(),
                "revisions": REVISIONS}
    with Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=False, manifest=deepcopy(expected)))
        session.commit()

        @event.listens_for(engine, "before_cursor_execute")
        def record(connection, cursor, statement, params, context, executemany):
            if statement.startswith("UPDATE sql_security_state"):
                updates.append(statement)

        def get(*args, **kwargs):
            if kwargs.get("with_for_update"):
                checks.append("lock")
            return session.get(*args, **kwargs)

        proxy = SimpleNamespace(get=get, add=session.add, flush=session.flush, connection=lambda: connection)
        yield SimpleNamespace(adapter=adapter, session=session, proxy=proxy, checks=checks,
                              updates=updates, connection=connection, expected=expected)
    engine.dispose()


def prices_select(connection):
    return next(row for row in connection.state
                if row.object_name == "prices" and row.privilege == "SELECT")


def deploy(s, revisions=REVISIONS):
    s.checks.clear()
    s.adapter.initialize(s.proxy, revisions=revisions)
    s.session.commit()


def test_unchanged_deployment_reads_nothing_and_writes_nothing(security):
    s = security
    for _ in range(2):
        deploy(s)
        # No login probe, routine sweep, table policies or grant comparison.
        assert s.checks == ["lock"]
    assert s.connection.statements == s.updates == []
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


@pytest.mark.parametrize("cause", ["system_migrations", "first_setup", "no_recorded_revisions"])
def test_first_setup_and_system_migrations_run_the_full_check_once(security, cause):
    s = security
    state = s.session.get(SQLSecurityState, 1)
    revisions = REVISIONS
    if cause == "system_migrations":
        # System migrations change catalog rows without the hooks that keep grants in step.
        revisions = ["0014_next"]
    elif cause == "first_setup":
        state.ready = False
    else:
        state.manifest = {key: value for key, value in s.expected.items() if key != "revisions"}
    s.session.commit()
    s.updates.clear()
    deploy(s, revisions)
    assert s.checks == ["lock", "routines", "policies"]
    # Only the first setup sets login passwords; the database already matches the plan.
    assert s.connection.changes() == ([PASSWORD] if cause == "first_setup" else [])
    assert s.session.get(SQLSecurityState, 1).manifest == {**s.expected, "revisions": revisions}
    s.connection.statements.clear()
    deploy(s, revisions)
    assert s.checks == ["lock"] and s.connection.statements == []


def test_rotated_password_sets_login_passwords_without_a_full_check(security):
    s = security
    s.session.get(SQLSecurityState, 1).manifest = {**s.expected, "credentials": "old"}
    s.session.commit()
    deploy(s)
    assert s.checks == ["lock"]
    assert s.connection.changes() == [PASSWORD]
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


def test_pending_changes_are_applied_without_a_full_check(security):
    s = security
    s.session.get(SQLSecurityState, 1).pending = True
    s.session.commit()
    deploy(s)
    assert s.checks == ["lock"]
    assert s.connection.changes() == []
    state = s.session.get(SQLSecurityState, 1)
    assert not state.pending and state.manifest == s.expected


def test_failed_password_reset_does_not_checkpoint_and_the_retry_repairs(security, monkeypatch):
    s = security
    s.session.get(SQLSecurityState, 1).manifest = {**s.expected, "credentials": "old"}
    s.session.commit()

    def fail(*args, **kwargs):
        raise SQLExecutionError(code="injected_repair_failure")

    original = s.adapter._set_passwords
    monkeypatch.setattr(s.adapter, "_set_passwords", fail)
    with pytest.raises(SQLExecutionError):
        s.adapter.initialize(s.proxy, revisions=REVISIONS)
    s.session.rollback()
    assert s.session.get(SQLSecurityState, 1).manifest["credentials"] == "old"
    monkeypatch.setattr(s.adapter, "_set_passwords", original)
    s.connection.statements.clear()
    deploy(s)
    assert s.connection.changes() == [PASSWORD]
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


def test_outside_drift_is_left_to_the_daily_check(security):
    s = security
    s.connection.state.remove(prices_select(s.connection))
    # A catalog change applies only what it changed, and a deployment does not sweep.
    s.adapter.reconcile(s.proxy)
    deploy(s)
    assert s.connection.changes() == []
    assert s.adapter.check(s.proxy, revisions=REVISIONS) == 1
    assert s.connection.changes() == [GRANT]


@pytest.mark.parametrize(("damage", "changes"), [
    ("none", []), ("grant", [GRANT]), ("credentials", [PASSWORD]), ("password", [PASSWORD]),
])
def test_check_probes_logins_before_the_lock_and_counts_its_repairs(security, monkeypatch, damage, changes):
    s = security
    if damage == "grant":
        s.connection.state.remove(prices_select(s.connection))
    elif damage == "credentials":
        s.session.get(SQLSecurityState, 1).manifest = {**s.expected, "credentials": "old"}
        s.session.commit()
    elif damage == "password":
        monkeypatch.setattr(s.adapter, "logins_valid", lambda session: s.checks.append("logins") and False)
    s.updates.clear()
    assert s.adapter.check(s.proxy, revisions=REVISIONS) == len(changes)
    s.session.commit()
    # The probe opens a connection per login, so it runs before callers must wait.
    assert s.checks == ["logins", "lock", "routines", "policies"]
    assert s.connection.changes() == changes
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected
    assert len(s.updates) == (1 if damage == "credentials" else 0)


def test_check_restores_a_missing_security_state(security):
    s = security
    s.session.delete(s.session.get(SQLSecurityState, 1))
    s.session.commit()
    assert s.adapter.check(s.proxy, revisions=REVISIONS) == 1
    s.session.commit()
    state = s.session.get(SQLSecurityState, 1)
    assert state.ready and not state.pending and state.manifest == s.expected
    assert s.connection.changes() == [PASSWORD]


def test_check_login_network_failure_fails_closed(security, monkeypatch):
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
        s.adapter.check(s.proxy, revisions=REVISIONS)
    assert failure.value.code == "sql_identity_validation_unavailable"
    assert s.connection.changes() == s.updates == []


def test_check_busy_login_conservatively_sets_passwords(security, monkeypatch):
    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    s = security
    monkeypatch.setattr(s.adapter, "logins_valid", PostgreSQLAccess.logins_valid.__get__(s.adapter))

    class Busy(Exception):
        sqlstate = "53300"

    def busy(*args):
        raise Busy()

    monkeypatch.setattr(adapter, "validate_login", busy)
    s.adapter.check(s.proxy, revisions=REVISIONS)
    assert s.connection.changes() == [PASSWORD]


def test_check_connection_authentication_error_without_sqlstate_sets_passwords(security, monkeypatch):
    import psycopg

    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    s = security
    monkeypatch.setattr(s.adapter, "logins_valid", PostgreSQLAccess.logins_valid.__get__(s.adapter))

    def fail(*args):
        # libpq startup failures do not necessarily carry server SQLSTATE.
        raise psycopg.OperationalError("test-only connection failure")

    monkeypatch.setattr(adapter, "validate_login", fail)
    s.adapter.check(s.proxy, revisions=REVISIONS)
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
    connection = SimpleNamespace(execute=lambda *args: SimpleNamespace(one=lambda: row, scalar=lambda: False))
    assert access()._owner_role_statements(connection) == changes


def test_owner_role_creates_in_the_schemas_of_managed_namespaces():
    """ADR 0042: a namespace is a schema, and mt_owner owns the tables in it."""
    row = SimpleNamespace(login="api", attributes="[false, false, true, 8, false]", member=True,
                          public_grantable=True, public_privileges=2, catalog_public=False)
    connection = SimpleNamespace(execute=lambda *args: SimpleNamespace(
        one=lambda: row, scalar=lambda: True, scalars=lambda: ["ledger"]))
    assert access()._owner_role_statements(connection) == [
        'GRANT USAGE, CREATE ON SCHEMA "ledger" TO "mt_owner"']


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


def test_check_policy_change_applies_only_grant_difference_and_one_manifest_write(security, monkeypatch):
    from tests.permissions.test_incremental_security import grant

    s = security
    before = {**deepcopy(BASE), "privileges": [["ns_r", "public", "prices", True]]}
    desired = deepcopy(before)
    s.connection.state += [grant("ns_r", "TABLE", "public", "prices", privilege)
                           for privilege in ("INSERT", "UPDATE", "DELETE")]
    s.session.get(SQLSecurityState, 1).manifest = {
        **before, **{k: s.expected[k] for k in ("objects", "credentials", "revisions")}}
    s.session.commit()
    s.updates.clear()
    monkeypatch.setattr(s.adapter, "plan", lambda session: deepcopy(desired))

    def inspect(session, **kwargs):
        s.checks.append("policies")
        desired["privileges"] = deepcopy(BASE["privileges"])

    monkeypatch.setattr(s.adapter, "refresh_policies", inspect)
    assert s.adapter.check(s.proxy, revisions=REVISIONS) == 2
    s.session.commit()
    assert s.connection.changes() == [
        'REVOKE ALL ON TABLE "public"."prices" FROM "ns_r"',
        'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"',
    ]
    assert len(s.updates) == 1
    assert s.session.get(SQLSecurityState, 1).manifest == s.expected


@pytest.mark.parametrize("count", [2, 20])
def test_policy_refresh_queries_do_not_grow_with_tables(count):
    from metatables.api.backend.backends.access import DatabaseAccess
    from metatables.api.backend.persistence.models import Base, MetaTable, SQLTablePolicy

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    source = SimpleNamespace(uid=uuid4(), connection=SimpleNamespace(default_schema="public"))
    with Session(engine) as session:
        for n in range(count):
            table = MetaTable(uid=uuid4(), data_source_uid=source.uid, kind="relational",
                              management_mode="platform_managed", schema_management_mode="alembic_managed",
                              protect_from_deletion=True, provisioning_status="active",
                              physical_schema="public", physical_table_name=f"t{n}", identifier=f"t{n}")
            session.add(table)
            session.flush()
            session.add(SQLTablePolicy(table_uid=table.uid, schema_name="public", table_name=f"t{n}",
                                       writable=False, cascade_targets=[]))
        session.commit()

    class Access(DatabaseAccess):
        def inspect_tables(self, connection, tables, *, optional=()):
            return {table.uid: (False, set()) for table in tables}

    statements = []
    event.listen(engine, "before_cursor_execute",
                 lambda connection, cursor, statement, *args: statements.append(statement))
    access = Access(SimpleNamespace(source=source, catalog=SimpleNamespace(
        registration_schema=lambda source, name: name or "public")))
    with Session(engine) as session:
        access.refresh_policies(session)
    # One read of the tables and one of their policies; unchanged policies write nothing.
    assert len(statements) == 2
    engine.dispose()


def _missing_relation(table):
    connection = RecordingConnection()
    connection.execute = lambda statement, parameters=None: Result(rows=[SimpleNamespace(
        schema_name="public", table_name=table.physical_table_name, login="api", relkind=None,
        owner=None, owned=None, public_grants=False, definer_trigger=False, cascades=None)])
    return connection


def test_a_missing_relation_is_refused_by_name_unless_it_is_only_in_scope():
    """MetaTables #109: the refusal names its table; a table merely in scope is skipped."""
    table = SimpleNamespace(uid=uuid4(), physical_schema="public", physical_table_name="gone",
                            management_mode="platform_managed", table_contract={})
    with pytest.raises(SQLExecutionError) as refused:
        access().inspect_tables(_missing_relation(table), [table])
    assert refused.value.code == "ordinary_table_required"
    assert str(table.uid) in refused.value.detail and "public.gone" in refused.value.detail
    connection = _missing_relation(table)
    assert access().inspect_tables(connection, [table], optional={table.uid}) == {}
    assert connection.changes() == []


def test_policy_refresh_keeps_the_policy_of_a_scope_only_table_whose_relation_is_gone():
    from metatables.api.backend.backends.access import DatabaseAccess
    from metatables.api.backend.persistence.models import Base, MetaTable, SQLTablePolicy

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    source = SimpleNamespace(uid=uuid4(), connection=SimpleNamespace(default_schema="public"))
    uids = {}
    with Session(engine) as session:
        for name in ("child", "dropped_parent"):
            table = MetaTable(uid=uuid4(), data_source_uid=source.uid, kind="relational",
                              management_mode="platform_managed", schema_management_mode="alembic_managed",
                              protect_from_deletion=True, provisioning_status="active",
                              physical_schema="public", physical_table_name=name, identifier=name)
            session.add(table)
            session.flush()
            uids[name] = table.uid
            session.add(SQLTablePolicy(table_uid=table.uid, schema_name="public", table_name=name,
                                       writable=True, cascade_targets=[]))
        session.commit()

    class Access(DatabaseAccess):
        def validate_table(self, connection, table):
            if table.physical_table_name == "dropped_parent":
                raise SQLExecutionError(code="ordinary_table_required")
            return False

        def cascade_targets(self, connection, table):
            return set()

    access = Access(SimpleNamespace(source=source, catalog=SimpleNamespace(
        registration_schema=lambda source, name: name or "public")))
    with Session(engine) as session:
        access.refresh_policies(session, tables=set(uids.values()), required={uids["child"]})
        assert session.get(SQLTablePolicy, uids["child"]).writable is False
        assert session.get(SQLTablePolicy, uids["dropped_parent"]).writable is True
        with pytest.raises(SQLExecutionError) as refused:
            access.refresh_policies(session, tables=set(uids.values()), required=set(uids.values()))
        assert str(uids["dropped_parent"]) in refused.value.detail
    engine.dispose()
