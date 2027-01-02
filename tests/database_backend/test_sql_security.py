"""Database-enforced access: identical caller scenarios on every real engine."""

import json
import os
import socket
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import granted_tables, install_session_security
from metatables.api.backend.backends.contracts import PhysicalIntrospectionError, SQLExecutionError
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.database import upgrade_catalog
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    MetaTable,
    Namespace,
    SQLPrincipal,
    SQLSecurityState,
)


@pytest.fixture
def secured(engine, source, backend):
    upgrade_catalog(engine)
    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    meta = sa.MetaData()
    allowed = sa.Table(
        "allowed",
        meta,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("value", sa.Integer),
        schema=schema,
    )
    denied = sa.Table(
        "denied",
        meta,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("value", sa.Integer),
        schema=schema,
    )
    with engine.begin() as connection:
        meta.create_all(connection)
        connection.execute(allowed.insert(), [dict(id=1, value=7), dict(id=2, value=9)])
        connection.execute(denied.insert(), dict(id=1, value=99))
    reader, writer, outsider, team = [uuid4() for _ in range(4)]
    namespace = uuid4()
    table_uid = uuid4()
    with Session(engine) as session:
        session.add(Namespace(uid=namespace, data_source_uid=source.uid, name="shared"))
        session.flush()
        session.add(
            MetaTable(
                uid=table_uid,
                data_source_uid=source.uid,
                namespace_uid=namespace,
                physical_schema=schema or "public",
                physical_table_name="allowed",
                kind="relational",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                table_contract={},
            )
        )
        session.flush()
        grants = GrantRepository(session)
        grants.set_table_grant(table_uid=table_uid, principal_kind="user", principal_uid=reader, role="data_viewer")
        grants.set_table_grant(
            table_uid=table_uid, principal_kind="user", principal_uid=writer, role="owner"
        )
        grants.set_namespace_grant(
            namespace_uid=namespace, principal_kind="team", principal_uid=team, role="editor"
        )
        backend.access.initialize(session)
        session.commit()

    def execute(sql, *, user=reader, write=False, teams=(), **kwargs):
        with Session(engine) as session:
            identity = backend.access.admit(
                session, TrustedActorFacts(user, True, frozenset(teams)), write=write
            )
            session.commit()
        return backend.sql.execute(
            identity=identity, sql_text=sql, operation="update" if write else "select", **kwargs
        )

    return SimpleNamespace(
        execute=execute,
        reader=reader,
        writer=writer,
        outsider=outsider,
        team=team,
        table_uid=table_uid,
    )


def test_read_write_and_ungranted_tables(secured):
    assert secured.execute("SELECT SUM(value) AS total FROM allowed")["rows"] == [{"total": 16}]
    for query in (
        "SELECT * FROM denied",
        "SELECT * FROM allowed JOIN denied ON allowed.id=denied.id",
        "SELECT * FROM allowed WHERE EXISTS(SELECT 1 FROM denied)",
    ):
        with pytest.raises(SQLExecutionError):
            secured.execute(query, user=secured.writer)
    with pytest.raises(SQLExecutionError):
        secured.execute("UPDATE allowed SET value=1", write=True)
    secured.execute("UPDATE allowed SET value=11", user=secured.writer, write=True)
    assert secured.execute("SELECT SUM(value) AS total FROM allowed")["rows"] == [{"total": 22}]


def test_read_mode_cannot_write_even_for_writer(secured):
    with pytest.raises(SQLExecutionError):
        secured.execute("DELETE FROM allowed", user=secured.writer)
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]


def test_query_api_preserves_database_diagnostics(api_client, source):
    result = api_client.http.post(
        "/meta-tables/run-query/",
        json={"data_source_uid": str(source.uid), "sql": "SELECT unknown_column"},
    )
    assert result.status_code == 400, result.text
    error = result.json()["detail"]
    assert error["code"] == "compiled_sql_database_error"
    # A MySQL login without any object grants cannot select its default database.
    # Both failures must retain the database diagnostic, not just our error code.
    assert "unknown_column" in error["detail"] or (source.class_type == "mysql" and "Access denied" in error["detail"])
    assert error["detail"] != error["code"]


def test_sqlite_query_api_preserves_schema_permission_denial(api_client, source):
    if source.class_type != "sqlite":
        return
    result = api_client.http.post(
        "/meta-tables/run-query/",
        json={
            "data_source_uid": str(source.uid),
            "sql": "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name;",
        },
    )
    assert result.status_code == 400, result.text
    assert result.json()["detail"] == {
        "code": "compiled_sql_database_error",
        "detail": "access to sqlite_master.name is prohibited",
    }


def test_catalog_and_schema_are_inaccessible(secured, source):
    schema = "metatables." if source.class_type in {"postgresql", "timescale_db"} else ""
    for query in (
        f"SELECT * FROM {schema}meta_table",
        f"SELECT ciphertext FROM {schema}credential",
        f"DELETE FROM {schema}credential_vault",
        f"DELETE FROM {schema}sql_security_state",
        "DROP TABLE allowed",
        "CREATE TABLE unauthorized (id int)",
    ):
        with pytest.raises(SQLExecutionError):
            secured.execute(query, user=secured.writer, write=True)


def test_stored_teams_change_only_from_a_fresh_membership_answer(engine, backend, secured):
    """A pod's day-old membership answer cannot flip a login's database roles (SDK #225)."""
    from metatables.api.backend.domain.permission_rules import WRITE_MEMBERSHIP_MAX_AGE_SECONDS
    from metatables.api.backend.persistence.models import SQLPrincipal

    asked = []

    def admit(cached, fresh, *, write=False):
        def check(max_age):
            asked.append(max_age)
            return frozenset(fresh if max_age == 0 else cached)
        with Session(engine) as session:
            backend.access.admit_committed(
                session, TrustedActorFacts(secured.outsider, True, frozenset(cached), check_teams=check),
                write=write)
            session.commit()

    def stored():
        with Session(engine) as session:
            return session.get(SQLPrincipal, secured.outsider).teams

    team = secured.team
    admit([team], [team])  # A first login stores a fresh answer.
    assert asked == [0] and stored() == [str(team)]
    asked.clear()
    admit([team], [])  # A cached answer that matches reads without asking.
    assert asked == []
    admit([], [team])  # One that disagrees asks once; the fresh answer decides.
    assert asked == [0] and stored() == [str(team)]
    asked.clear()
    admit([team], [team], write=True)  # A write accepts an answer at most a minute old.
    assert asked == [WRITE_MEMBERSHIP_MAX_AGE_SECONDS]


def test_team_namespace_membership_is_revoked(secured):
    secured.execute(
        "UPDATE allowed SET value=8", user=secured.outsider, write=True, teams=[secured.team]
    )
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT * FROM allowed", user=secured.outsider)


def test_grant_revocation_updates_database(engine, backend, secured):
    secured.execute("SELECT * FROM allowed")
    with Session(engine) as session:
        install_session_security(session, lambda: backend)
        GrantRepository(session).revoke_table_grant(
            table_uid=secured.table_uid, principal_kind="user", principal_uid=secured.reader
        )
        session.commit()
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT * FROM allowed")


def test_row_limit_does_not_rewrite_statement(secured):
    result = secured.execute("SELECT * FROM allowed ORDER BY id", max_rows=1, offset=1)
    assert result["rows"] == [{"id": 2, "value": 9}]


def test_batch_and_identity_switch_cannot_escalate(secured, source):
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT 1; DELETE FROM allowed", user=secured.writer)
    escalation = {
        "sqlite": "ATTACH DATABASE ':memory:' AS escape",
        "postgresql": "SELECT set_config('role', 'mt_owner', false)",
        "timescale_db": "SELECT set_config('role', 'mt_owner', false)",
        "mysql": "SET ROLE 'root'@'%'",
        "mssql": "EXECUTE AS USER = 'dbo'",
    }
    with pytest.raises(SQLExecutionError):
        secured.execute(escalation[source.class_type], user=secured.writer, write=True)
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]


def test_api_deadline_cancels_database_work(secured, source):
    from time import monotonic

    statement = {
        "sqlite": "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x) SELECT sum(n) FROM x",
        "postgresql": "SELECT set_config('statement_timeout', '0', false), pg_sleep(10)",
        "timescale_db": "SELECT set_config('statement_timeout', '0', false), pg_sleep(10)",
        "mysql": "SELECT SLEEP(10)",
        "mssql": "WAITFOR DELAY '00:00:10'",
    }[source.class_type]
    start = monotonic()
    with pytest.raises(SQLExecutionError):
        secured.execute(statement, statement_timeout_ms=100)
    assert monotonic() - start < 5


@pytest.mark.parametrize("path", ["caller_sql", "table_operation"])
def test_cancelling_many_queries_does_not_end_the_process(backend, secured, source, monkeypatch, path):
    """A SQL Server cancel could use a statement that had just been closed (#215).

    Caller SQL then crashed within 100 cancels. A table operation could need more, up to
    1,500, so its order of cancel and close is also tested without a server.
    """
    if source.class_type != "mssql":
        return  # The other drivers cancel a connection, not a statement that is closed meanwhile.
    timer, statement, cancelled = threading.Timer, "WAITFOR DELAY '00:00:02'", 0
    if path == "table_operation":
        monkeypatch.setattr(threading, "Timer", lambda seconds, cancel: timer(0.02, cancel))
    for _ in range(100):
        try:
            if path == "caller_sql":
                secured.execute(statement, statement_timeout_ms=20)
            else:  # SQLAlchemy closes a failed statement by itself.
                with backend.tables.connection(
                    write=False, operation="test", error=PhysicalIntrospectionError,
                ) as connection:
                    connection.exec_driver_sql(statement)
        except (SQLExecutionError, PhysicalIntrospectionError):
            cancelled += 1
    assert cancelled > 90  # A cancel that comes before its statement does not stop it.


def test_postgresql_privileged_routines_and_inherited_drift(engine, backend, secured, source):
    if source.class_type not in {"postgresql", "timescale_db"}:
        return  # PostgreSQL-only mechanisms; the generic tests still run everywhere.
    secured.execute("SELECT * FROM allowed")
    login = backend.access.role("login", secured.reader)
    invoker = backend.access.role("invoker", "routines")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE FUNCTION public.elevated_read() RETURNS int LANGUAGE SQL SECURITY DEFINER AS 'SELECT value FROM public.denied WHERE id=1'"
        )
        connection.exec_driver_sql(
            "CREATE FUNCTION public.invoker_read() RETURNS int LANGUAGE SQL SECURITY INVOKER AS 'SELECT value FROM public.allowed WHERE id=1'"
        )
        connection.exec_driver_sql("GRANT EXECUTE ON FUNCTION public.elevated_read() TO PUBLIC")
        connection.exec_driver_sql(f'GRANT EXECUTE ON FUNCTION public.elevated_read() TO "{login}"')
        group = "escape_" + uuid4().hex[:16]
        connection.exec_driver_sql(f'CREATE ROLE "{group}"')
        connection.exec_driver_sql(f'GRANT EXECUTE ON FUNCTION public.elevated_read() TO "{group}"')
        connection.exec_driver_sql(f'GRANT "{group}" TO "{login}"')
        connection.exec_driver_sql(f'GRANT "{group}" TO "{invoker}"')
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()
    assert secured.execute("SELECT public.invoker_read() AS value")["rows"] == [{"value": 7}]
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT public.elevated_read()")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE FUNCTION public.new_elevated() RETURNS int LANGUAGE SQL SECURITY DEFINER AS 'SELECT 99'"
        )
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT public.new_elevated()")
    with engine.begin() as connection:
        connection.exec_driver_sql(f'REVOKE ALL ON FUNCTION public.elevated_read() FROM "{group}"')
        connection.exec_driver_sql(f'DROP ROLE "{group}"')


def test_auto_ontology_and_callers_never_reach_each_others_tables(engine, backend, secured, source):
    """It has a schema and a login of its own in this database (ADR 0038)."""
    if source.class_type not in {"postgresql", "timescale_db"}:
        return  # It needs PostgreSQL.
    from api.auto_ontology.database import LOGIN, SCHEMA, admit

    password = backend.access.password(LOGIN)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {SCHEMA} CREATE TABLE someone_elses (id int)")
    with pytest.raises(RuntimeError, match="already holds other tables"), engine.begin() as connection:
        admit(connection, password)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP SCHEMA {SCHEMA} CASCADE")
    for _ in range(2):  # every deployment repeats it
        with engine.begin() as connection:
            admit(connection, password)
    own = sa.create_engine(engine.url.set(username=LOGIN, password=password), poolclass=sa.NullPool)
    with own.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE hidden_names AS SELECT 'payroll' AS name")
        connection.exec_driver_sql("CREATE FUNCTION names() RETURNS SETOF text LANGUAGE SQL AS 'SELECT name FROM hidden_names'")
    for statement in ("SELECT * FROM public.allowed", "SELECT * FROM metatables.meta_table", "CREATE SCHEMA another",
                      "SET ROLE mt_owner"):
        with pytest.raises(sa.exc.ProgrammingError, match="permission denied"), own.begin() as connection:
            connection.exec_driver_sql(statement)
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()
    for statement in (f"SELECT * FROM {SCHEMA}.hidden_names", f"SELECT * FROM {SCHEMA}.names()"):
        with pytest.raises(SQLExecutionError):
            secured.execute(statement)
    with engine.connect() as connection:
        assert set(connection.exec_driver_sql(
            "SELECT DISTINCT pg_get_userbyid(acl.grantee) FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) acl "
            f"WHERE n.nspname = '{SCHEMA}'").scalars()) == {LOGIN, engine.url.username}


def test_rolled_back_revocation_keeps_access(engine, backend, secured):
    secured.execute("SELECT * FROM allowed")
    with Session(engine) as session:
        install_session_security(session, lambda: backend)
        GrantRepository(session).revoke_table_grant(
            table_uid=secured.table_uid, principal_kind="user", principal_uid=secured.reader
        )
        session.flush()
        session.rollback()
        session.commit()  # A reused session must not publish aborted permission work.
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]


def test_unready_security_blocks_caller_sessions(engine, secured):
    from metatables.api.backend.persistence.models import SQLSecurityState

    with Session(engine) as session:
        session.get(SQLSecurityState, 1).ready = False
        session.commit()
    with pytest.raises(SQLExecutionError, match="sql_security_not_initialized"):
        secured.execute("SELECT 1")


def test_triggered_writes_are_withheld(engine, backend, secured, source):
    if source.class_type in {"postgresql", "timescale_db"}:
        statements = [
            "CREATE FUNCTION public.elevated_trigger() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$ BEGIN UPDATE public.denied SET value=0; RETURN NEW; END $$",
            "CREATE TRIGGER elevated AFTER UPDATE ON public.allowed FOR EACH ROW EXECUTE FUNCTION public.elevated_trigger()",
        ]
    elif source.class_type == "mysql":
        statements = [
            "CREATE TRIGGER elevated AFTER UPDATE ON allowed FOR EACH ROW UPDATE denied SET value=0"
        ]
    elif source.class_type == "mssql":
        statements = [
            "CREATE TRIGGER dbo.elevated ON dbo.allowed AFTER UPDATE AS UPDATE dbo.denied SET value=0"
        ]
    else:
        statements = [
            "CREATE TRIGGER elevated AFTER UPDATE ON allowed BEGIN UPDATE denied SET value=0; END"
        ]
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]
    with pytest.raises(SQLExecutionError):
        secured.execute("UPDATE allowed SET value=0", user=secured.writer, write=True)


def test_tables_referencing_a_table_never_change_who_may_write_it(engine, backend, secured, source):
    # Each referencing table's own foreign key decides what happens to its rows (ADR 0007).
    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    metadata = sa.MetaData(schema=schema)
    sa.Table("allowed", metadata, sa.Column("id", sa.Integer, primary_key=True))
    child = sa.Table(
        "cascade_child",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("allowed.id", ondelete="CASCADE")),
    )
    grandchild = sa.Table(
        "cascade_grandchild",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("child_id", sa.Integer, sa.ForeignKey("cascade_child.id", ondelete="CASCADE")),
    )
    with engine.begin() as connection:
        metadata.create_all(connection, tables=[child, grandchild])
        connection.execute(child.insert(), dict(id=1, parent_id=1))
        connection.execute(grandchild.insert(), dict(id=1, child_id=1))
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()

    def writable(user, teams=()):
        with Session(engine) as session:
            identity = backend.access.admit(
                session, TrustedActorFacts(user, True, frozenset(teams)), write=True
            )
            session.commit()
            manifest = session.get(SQLSecurityState, 1).manifest
        return {table for _, table in granted_tables(manifest, identity.role)[1]}

    # Neither caller can access the unregistered referencing tables.
    assert writable(secured.writer) == {"allowed"}
    assert writable(secured.outsider, {secured.team}) == {"allowed"}
    secured.execute("DELETE FROM allowed WHERE id=1", user=secured.writer, write=True)
    with engine.connect() as connection:
        for table in (child, grandchild):
            assert connection.execute(sa.select(sa.func.count()).select_from(table)).scalar() == 0


def test_provider_version_and_reserved_tables_cannot_be_written(engine, backend, secured):
    with Session(engine) as session:
        install_session_security(session, lambda: backend)
        table = session.get(MetaTable, secured.table_uid)
        table.management_mode = "platform_managed"
        table.schema_management_mode = "alembic_managed"
        table.protect_from_deletion = True
        session.commit()
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]
    with pytest.raises(SQLExecutionError):
        secured.execute("UPDATE allowed SET value=0", user=secured.writer, write=True)
    with Session(engine) as session:
        install_session_security(session, lambda: backend)
        session.get(MetaTable, secured.table_uid).provisioning_status = "reserved"
        session.commit()
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT * FROM allowed", user=secured.writer)


def test_mysql_interrupted_reconciliation_is_durable(engine, backend, secured, source, monkeypatch):
    if source.class_type != "mysql":
        return
    from metatables.api.backend.persistence.models import SQLSecurityState

    secured.execute("SELECT * FROM allowed")
    original = backend.access.apply

    def unavailable(*args, **kwargs):
        raise RuntimeError("injected interruption after durable catalog commit")

    monkeypatch.setattr(backend.access, "apply", unavailable)
    with Session(engine) as session:
        install_session_security(session, lambda: backend)
        GrantRepository(session).revoke_table_grant(
            table_uid=secured.table_uid, principal_kind="user", principal_uid=secured.reader
        )
        with pytest.raises(SQLExecutionError, match="sql_permission_reconciliation_pending"):
            session.commit()
    with Session(engine) as session:
        assert session.get(SQLSecurityState, 1).pending
    with pytest.raises(SQLExecutionError, match="sql_permission_reconciliation_pending"):
        secured.execute("SELECT * FROM allowed")
    monkeypatch.setattr(backend.access, "apply", original)
    with Session(engine) as session:
        identity = backend.access.admit_committed(
            session, TrustedActorFacts(secured.reader, True, frozenset()), write=False
        )
        with pytest.raises(SQLExecutionError):
            backend.sql.execute(identity=identity, sql_text="SELECT * FROM allowed")
    with Session(engine) as session:
        assert not session.get(SQLSecurityState, 1).pending


def test_postgresql_column_and_schema_privilege_drift(engine, backend, secured, source):
    if source.class_type not in {"postgresql", "timescale_db"}:
        return
    secured.execute("SELECT * FROM allowed")
    login = backend.access.role("login", secured.reader)
    with engine.begin() as connection:
        connection.exec_driver_sql(f'GRANT SELECT(value) ON public.denied TO "{login}"')
        connection.exec_driver_sql(f'GRANT CREATE ON SCHEMA public TO "{login}"')
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT value FROM denied")
    with pytest.raises(SQLExecutionError):
        secured.execute("CREATE TABLE public.escape(id int)", write=True)


def test_timescale_hypertable_obeys_parent_grants(engine, backend, secured, source):
    if source.class_type != "timescale_db":
        return
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS timescaledb")
        connection.exec_driver_sql(
            "SELECT public.create_hypertable('public.allowed', public.by_range('id', 10), migrate_data=>true)"
        )
    with Session(engine) as session:
        backend.access.reconcile(session, inspect_objects=True)
        session.commit()
    assert secured.execute("SELECT SUM(value) AS total FROM allowed")["rows"] == [{"total": 16}]
    secured.execute("INSERT INTO allowed(id,value) VALUES (15,10)", user=secured.writer, write=True)
    assert secured.execute("SELECT SUM(value) AS total FROM allowed")["rows"] == [{"total": 26}]
    with pytest.raises(SQLExecutionError):
        secured.execute("SELECT * FROM allowed", user=secured.outsider)


def test_postgresql_createrole_without_superuser(engine, source):
    if source.class_type != "postgresql":
        return
    from dataclasses import replace

    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.persistence.database import create_catalog_engine

    api_login = "api_" + uuid4().hex[:20]
    password = "TestOnly-Creator-92!"
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"CREATE ROLE \"{api_login}\" LOGIN CREATEROLE PASSWORD '{password}'"
        )
        database = connection.exec_driver_sql("SELECT current_database()").scalar()
        connection.exec_driver_sql(f'ALTER DATABASE "{database}" OWNER TO "{api_login}"')
        if connection.exec_driver_sql("SELECT 1 FROM pg_roles WHERE rolname='mt_owner'").scalar():
            connection.exec_driver_sql(f'GRANT mt_owner TO "{api_login}" WITH ADMIN OPTION')
    limited = create_catalog_engine(engine.url.set(username=api_login, password=password))
    selected = replace(
        source, connection=replace(source.connection, database_user=api_login, password=password)
    )
    backend = backend_for(selected)
    try:
        upgrade_catalog(limited)
        with limited.begin() as connection:
            assert not connection.exec_driver_sql(
                "SELECT rolsuper FROM pg_roles WHERE rolname=current_user"
            ).scalar()
            connection.exec_driver_sql("CREATE TABLE public.managed(id int PRIMARY KEY)")
            connection.exec_driver_sql("INSERT INTO public.managed VALUES (1)")
        user, uid = uuid4(), uuid4()
        with Session(limited) as session:
            session.add(
                MetaTable(
                    uid=uid,
                    data_source_uid=source.uid,
                    physical_schema="public",
                    physical_table_name="managed",
                    kind="relational",
                    management_mode="platform_managed",
                    schema_management_mode="backend_managed",
                    provisioning_status="active",
                    table_contract={},
                )
            )
            session.flush()
            GrantRepository(session).set_table_grant(
                table_uid=uid, principal_kind="user", principal_uid=user, role="data_viewer"
            )
            backend.access.initialize(session)
            identity = backend.access.admit(
                session, TrustedActorFacts(user, True, frozenset()), write=False
            )
            session.commit()
        assert backend.sql.execute(identity=identity, sql_text="SELECT * FROM managed")["rows"] == [
            {"id": 1}
        ]
        with limited.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT tableowner FROM pg_tables WHERE schemaname='public' AND tablename='managed'"
                ).scalar()
                == "mt_owner"
            )
    finally:
        limited.dispose()


def test_failed_security_check_is_recorded_and_never_pauses_sql(
    api_client, source, backend, physical_table, monkeypatch
):
    from metatables.api.app.routes.security import security_check_starter
    from metatables.api.backend.operations.security_check import run_security_check
    from metatables.api.backend.persistence.models import SQLSecurityState

    registered = api_client.http.post(
        "/meta-tables/register/",
        json={
            "data_source_uid": str(source.uid),
            "management_mode": "external_registered",
            "physical_schema": source.connection.default_schema,
            "physical_table_name": physical_table.name,
            "table_contract": {
                "columns": [
                    {"name": "at", "data_type": "datetime", "nullable": False, "primary_key": True},
                    {
                        "name": "symbol",
                        "data_type": "string",
                        "nullable": False,
                        "primary_key": True,
                    },
                    {"name": "value", "data_type": "float64", "nullable": True},
                ]
            },
        },
    )
    assert registered.status_code == 201, registered.text
    outcomes = []

    def job():
        # The daily check Job, run in-process: Hosted starts it on the platform (ADR 0023).
        with api_client.factory() as session:
            try:
                outcomes.append(run_security_check(session, backend.access, trigger="admin")["outcome"])
            except RuntimeError:
                outcomes.append("failed")
        return {"job_uid": "test", "requested_at": "now"}

    api_client.app.dependency_overrides[security_check_starter] = lambda: job
    access_type = type(backend.access)
    original = access_type.check

    def interrupted(self, session, **kwargs):
        raise RuntimeError("injected security check interruption")

    monkeypatch.setattr(access_type, "check", interrupted)
    assert api_client.http.post("/security/checks/").status_code == 202
    with api_client.factory() as session:
        state = session.get(SQLSecurityState, 1)
        assert state.ready and state.last_check["outcome"] == "failed"
    query = {
        "data_source_uid": str(source.uid),
        "sql": "SELECT COUNT(*) AS total FROM observations",
    }
    # A failed check never pauses caller SQL.
    allowed = api_client.http.post("/meta-tables/run-query/", json=query)
    assert allowed.status_code == 200, allowed.text
    monkeypatch.setattr(access_type, "check", original)
    assert api_client.http.post("/security/checks/").status_code == 202
    assert outcomes[0] == "failed" and outcomes[1] in {"passed", "repaired"}
    checked = api_client.http.post("/meta-tables/run-query/", json=query)
    assert checked.status_code == 200, checked.text
    assert checked.json()["results"] == [{"total": 0}]
    from metatables.api.app.auth.boundary import trusted_actor_facts

    api_client.app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
        api_client.user, True, frozenset(), False
    )
    assert api_client.http.post("/security/checks/").status_code == 403


def test_database_access_follows_the_tables_namespace(engine, backend, secured):
    """Only the roles of the namespace a table is in now reach it, and a removed namespace's are gone."""
    other, other_team = uuid4(), uuid4()

    def read(team):
        return secured.execute("SELECT * FROM allowed", user=secured.outsider, teams=[team])

    def change(action):
        with Session(engine) as session:
            install_session_security(session, lambda: backend)
            action(session)
            session.commit()

    with Session(engine) as session:
        first = session.get(MetaTable, secured.table_uid).namespace_uid
        source_uid = session.get(MetaTable, secured.table_uid).data_source_uid

    def create_other(session):
        session.add(Namespace(uid=other, data_source_uid=source_uid, name="other"))
        session.flush()
        GrantRepository(session).set_namespace_grant(
            namespace_uid=other, principal_kind="team", principal_uid=other_team, role="data_viewer")

    change(create_other)
    read(secured.team)
    with pytest.raises(SQLExecutionError):
        read(other_team)

    def move(session):
        session.get(MetaTable, secured.table_uid).namespace_uid = other
        session.flush()
        session.delete(session.get(Namespace, first))

    change(move)
    read(other_team)
    with pytest.raises(SQLExecutionError):
        read(secured.team)
    with Session(engine) as session:
        assert backend.access.role("namespace", first, True) not in session.get(SQLSecurityState, 1).manifest["roles"]
    # Direct sharing does not depend on the namespace.
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]


def test_admitted_callers_are_stored_as_the_whole_plan_would_store_them(engine, backend, secured):
    """PostgreSQL stores one caller's part of the manifest in place (#203)."""
    for teams in ([], [secured.team], [uuid4()], []):
        with Session(engine) as session:
            backend.access.admit_committed(
                session, TrustedActorFacts(secured.outsider, True, frozenset(teams)), write=False)
            backend.access.admit_committed(
                session, TrustedActorFacts(uuid4(), True, frozenset(teams), is_admin=not teams), write=True)
            session.commit()
        with Session(engine) as session:
            planned = json.loads(json.dumps(backend.access.plan(session)))
            manifest = session.get(SQLSecurityState, 1).manifest
        assert manifest["memberships"] == planned["memberships"]
        assert manifest["privileges"] == planned["privileges"]
        assert planned["roles"].items() <= manifest["roles"].items()


def test_the_api_knows_whether_an_admitted_caller_may_read_a_table(engine, backend, secured):
    with Session(engine) as session:
        for user, teams, readable in ((secured.reader, [], True), (secured.writer, [], True),
                                      (secured.outsider, [], False), (secured.outsider, [secured.team], True)):
            identity = backend.access.admit_committed(
                session, TrustedActorFacts(user, True, frozenset(teams)), write=False)
            assert backend.access.may_read(session, identity, secured.table_uid) is readable
            assert backend.access.may_read(session, identity, uuid4()) is False
            session.commit()


def test_a_deleted_caller_loses_its_database_roles_and_may_come_back(engine, source, backend, secured):
    """The hosted check forgets a deleted caller and drops its logins and user roles (#204)."""
    from metatables.api.backend.backends import connection_pool
    from metatables.api.backend.operations.security_check import run_security_check

    def check(*deleted):
        connection_pool.close_all()
        with Session(engine) as session:
            return run_security_check(session, backend.access, trigger="schedule",
                                      caller_deleted=lambda uid: uid in deleted)

    def read():
        return secured.execute("SELECT COUNT(*) AS count FROM allowed", user=secured.outsider, teams=[secured.team])

    assert read()["rows"] == [{"count": 2}]
    secured.execute("SELECT * FROM allowed")
    check()
    record = check(secured.outsider)
    assert record["callers"]["forgotten"] == [str(secured.outsider)]
    dropped = 0 if source.class_type == "sqlite" else 4
    assert record["retired_roles"] == {"dropped": dropped, "kept": []}
    with Session(engine) as session:
        assert session.get(SQLPrincipal, secured.outsider) is None
        assert not session.get(SQLSecurityState, 1).manifest.get("retired_roles")
    assert check()["retired_roles"] == {"dropped": 0, "kept": []}
    # The caller comes back with the access its Team has, and nobody else lost any.
    assert read()["rows"] == [{"count": 2}]
    assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]


def test_a_role_that_something_still_depends_on_is_kept(engine, engine_kind, backend, secured):
    """Dropping it would break what names it; the next checks still pass and try again (#204)."""
    from metatables.api.backend.backends import connection_pool
    from metatables.api.backend.operations.security_check import run_security_check

    if engine_kind == "sqlite":
        return  # SQLite has no roles.

    def check(*deleted):
        connection_pool.close_all()
        with Session(engine) as session:
            return run_security_check(session, backend.access, trigger="schedule",
                                      caller_deleted=lambda uid: uid in deleted)["retired_roles"]

    def admit(user):
        with Session(engine) as session:
            backend.access.admit_committed(session, TrustedActorFacts(user, True, frozenset()), write=False)

    admit(secured.outsider)
    role = backend.access.role("login" if engine.dialect.name == "postgresql" else "user", secured.outsider)
    create, drop, database = {
        "mysql": (f"CREATE DEFINER=`{role}`@`%%` VIEW needs_role AS SELECT 1 AS one", "DROP VIEW needs_role", None),
        "mssql": (f"CREATE USER needs_role WITHOUT LOGIN; ALTER ROLE [{role}] ADD MEMBER needs_role",
                  f"ALTER ROLE [{role}] DROP MEMBER needs_role; DROP USER needs_role", None),
        # The check itself refuses a role that owns something in the catalog's database.
    }.get(engine_kind, (f'CREATE SCHEMA needs_role AUTHORIZATION "{role}"', "DROP SCHEMA needs_role", "metatables_test"))
    elsewhere = sa.create_engine(engine.url.set(database=database or engine.url.database))
    try:
        with elsewhere.begin() as connection:
            connection.exec_driver_sql(create)
        try:
            assert check(secured.outsider) == {"dropped": 3, "kept": [role]}
            admit(uuid4())
            assert check() == {"dropped": 0, "kept": [role]}
            assert secured.execute("SELECT COUNT(*) AS count FROM allowed")["rows"] == [{"count": 2}]
        finally:
            with elsewhere.begin() as connection:
                connection.exec_driver_sql(drop)
    finally:
        elsewhere.dispose()
    assert check() == {"dropped": 1, "kept": []}


def test_a_login_that_is_still_connected_stops_no_other_drop(engine, engine_kind, backend, secured):
    """SQL Server refuses to drop a connected login; the others are dropped all the same (#204)."""
    from metatables.api.backend.backends import connection_pool
    from metatables.api.backend.operations.security_check import run_security_check

    if engine_kind == "sqlite":
        return  # SQLite has no roles.

    def check(*deleted):
        connection_pool.close_all()
        with Session(engine) as session:
            return run_security_check(session, backend.access, trigger="schedule",
                                      caller_deleted=lambda uid: uid in deleted)["retired_roles"]

    with Session(engine) as session:
        # Its Team's grant is what lets a MySQL login open the database.
        backend.access.admit_committed(
            session, TrustedActorFacts(secured.outsider, True, frozenset([secured.team])), write=False)
    login = backend.access.role("login", secured.outsider)
    connected = sa.create_engine(engine.url.set(username=login, password=backend.access.password(login)),
                                 poolclass=sa.pool.NullPool)
    kept = [login] if engine_kind == "mssql" else []
    try:
        with connected.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
            assert check(secured.outsider) == {"dropped": 4 - len(kept), "kept": kept}
    finally:
        connected.dispose()
    assert check() == {"dropped": len(kept), "kept": []}


def test_a_blocked_admission_reports_its_catalog_lock_wait(engine, source, secured, backend):
    """A request that waits for another's exclusive catalog lock says so (MetaTables #207)."""
    if source.class_type == "sqlite":
        return  # its lock is taken as a transaction begins, and not reported
    from concurrent.futures import ThreadPoolExecutor

    from metatables.api import request_timing
    from metatables.api.backend.persistence.locking import lock_catalog

    request_timing.time_statements()

    def admit():
        with request_timing.recording() as timings, Session(engine) as session:
            backend.access.admit_committed(
                session, TrustedActorFacts(secured.reader, True, frozenset()), write=False)
            session.commit()
        return timings

    admit()  # stores the caller's principal
    free = admit()
    with ThreadPoolExecutor(1) as threads:
        with request_timing.recording() as holder, Session(engine) as session:
            lock_catalog(session)
            waiting = threads.submit(admit)
            time.sleep(1.5)
            assert not waiting.done()
            session.commit()
        blocked = waiting.result(10)
    assert free.catalog_lock_wait < 0.5 <= blocked.catalog_lock_wait <= blocked.database
    assert blocked.catalog_lock_hold is None and holder.catalog_lock_hold >= 1.5


class CountingRelay:
    """Relays TCP to the database, counting the client's round trips.

    A round trip starts when the client sends after the server last answered.
    ``delay`` seconds are added to each, to see the wall time at a given latency.
    """

    def __init__(self, host, port, delay=0.0):
        self.target, self.delay, self.round_trips, self.sockets = (host, port), delay, 0, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
                server = socket.create_connection(self.target)
            except OSError:
                return
            self.sockets += [client, server]
            answered = threading.Event()
            answered.set()
            for source, sink, from_client in ((client, server, True), (server, client, False)):
                threading.Thread(
                    target=self._relay, args=(source, sink, from_client, answered), daemon=True
                ).start()

    def _relay(self, source, sink, from_client, answered):
        try:
            while data := source.recv(65536):
                if not from_client:
                    answered.set()
                elif answered.is_set():
                    answered.clear()
                    self.round_trips += 1
                    time.sleep(self.delay)
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for end in (source, sink):
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def close(self):
        # Shut each socket down first: a close alone leaves one a relay thread is still
        # reading open, so its database session outlives the test and blocks the
        # fixture's DROP DATABASE (MetaTables #145).
        for end in (self.listener, *self.sockets):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            end.close()


def test_postgresql_warm_statement_round_trips(engine, source, secured):
    """A warm read costs eight round trips to the database and a write nine (MetaTables #115).

    The catalog pool, the admission and the caller's session are the hosted API's own;
    the statement runs as ``POST /meta-tables/execute-operation/`` runs it. Set
    ``METATABLES_TEST_ROUND_TRIP_DELAY_MS`` and run with ``-s`` to see the wall time
    at that latency.
    """
    if source.class_type not in {"postgresql", "timescale_db"}:
        return
    from dataclasses import replace

    from metatables.api.backend.backends import connection_pool
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.persistence.database import create_catalog_engine

    relay = CountingRelay(source.connection.host, source.connection.port)
    catalog = connection_pool.limit_catalog_pool(
        create_catalog_engine(engine.url.set(host="127.0.0.1", port=relay.port)))
    backend = backend_for(replace(
        source, connection=replace(source.connection, host="127.0.0.1", port=relay.port)))

    def statement(sql, *, user, write):
        with Session(catalog) as session:
            identity = backend.access.admit_committed(
                session, TrustedActorFacts(user, True, frozenset()), write=write)
            result = backend.sql.execute(
                identity=identity, sql_text=sql, operation="update" if write else "select")
            session.commit()
        return result

    measured = {}
    try:
        for name, user, write, sql in (
            ("read", secured.reader, False, "SELECT value FROM allowed WHERE id = 1"),
            ("write", secured.writer, True, "UPDATE allowed SET value = value + 1 WHERE id = 1"),
        ):
            # The first statements store the caller's principal and open both connections.
            for _ in range(2):
                statement(sql, user=user, write=write)
            relay.round_trips = 0
            relay.delay = float(os.environ.get("METATABLES_TEST_ROUND_TRIP_DELAY_MS", 0)) / 1000
            started = time.perf_counter()
            result = statement(sql, user=user, write=write)
            measured[name] = (relay.round_trips, round((time.perf_counter() - started) * 1000))
            relay.delay = 0.0
            assert result["rows"] == [{"value": 7}] if not write else result["row_count"] == 1
        print(f"\n{source.class_type} warm statement (round trips, ms): {measured}")
        # The reader still cannot write, and the writer's three updates all committed.
        with pytest.raises(SQLExecutionError):
            statement("UPDATE allowed SET value = 0", user=secured.reader, write=False)
        assert secured.execute("SELECT value FROM allowed WHERE id = 1")["rows"] == [{"value": 10}]
        # The catalog's ping, BEGIN, guarded admission and COMMIT; the caller session's
        # start, statement, COMMIT and reset. A write also asks pg_locks what it changed,
        # for the statistics rebuild (MetaTables #117, ADR 0026; #145).
        assert {name: count for name, (count, _) in measured.items()} == {"read": 8, "write": 9}, measured
    finally:
        catalog.dispose()
        connection_pool.close_all()
        relay.close()
