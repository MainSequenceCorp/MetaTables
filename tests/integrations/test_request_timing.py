"""Where a hosted request spent its time, in the platform's request log (issue 47)."""

import asyncio
import logging
import sqlite3
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
import yaml
from fastapi import HTTPException

from metatables.api import request_timing
from metatables.api.backend.backends import connection_pool
from metatables.api.backend.backends.connection_pool import ServerPool
from metatables.contracts.transfer import operation_deadline
from tests.auth.test_runtime_bootstrap import bootstrap_client as bootstrap_client

FIELDS = {"thread_wait_ms", "connection_wait_ms", "db_ms", "db_statements"}
# What a row operation's completion log adds (MetaTables #106).
PHASES = {"admission_ms", "resolution_ms", "execution_ms", "serialization_ms"}


class Launcher:
    """Keeps what the platform's log API returns of each request's app fields: the
    ``data`` of the launcher's "HTTP request completed" line. It drops other
    fields it does not know (issue 115)."""

    def __init__(self, app):
        self.app, self.fields = app, {}

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)
        if scope["type"] == "http":
            self.fields[scope["path"]] = dict(scope["state"]["platform_log_fields"].get("data", {}))


def test_each_request_logs_its_timings_through_the_app(platform_caller_assertions, monkeypatch):
    from fastapi.testclient import TestClient

    from metatables.api.app.main import create_app

    monkeypatch.setattr("metatables.api.app.routes.caller.describe_user", lambda uid: None)
    monkeypatch.setattr("metatables.api.app.routes.caller.readable_teams", lambda uids: ({}, []))
    launcher = Launcher(create_app())
    with TestClient(launcher) as http:
        response = http.get("/caller/", headers=platform_caller_assertions.headers(uuid4()))
    assert response.status_code == 200
    fields = launcher.fields["/caller/"]
    assert FIELDS <= fields.keys()
    # Admission is the route's first step on a route thread.
    assert fields["thread_wait_ms"] > 0
    assert fields["connection_wait_ms"] == fields["db_ms"] == fields["db_statements"] == 0
    assert fields["admission_ms"] > 0
    assert "commit_ms" not in fields  # it committed nothing


def test_a_row_operation_logs_where_its_time_went(bootstrap_client, monkeypatch):
    monkeypatch.setattr("metatables.api.app.auth.boundary.sdk_actor_facts", lambda user_uid: (frozenset(), True))
    client, _, _ = bootstrap_client
    assert client.post("/runtime-bootstrap/migrate/").status_code == 200
    source = client.get("/runtime-context/", params={"transfer_contract": 1}).json()["data_source"]["uid"]
    logged, write = {}, request_timing.log_fields

    def log_fields(scope):
        logged[scope["path"]] = fields = write(scope)
        return fields

    monkeypatch.setattr(request_timing, "log_fields", log_fields)
    response = client.post("/meta-tables/execute-operation/", json={
        "dialect": "sqlite", "operation": "select", "data_source_uid": source,
        "statement": {"sql": "SELECT 1 AS one", "paramstyle": "qmark"}})
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == [{"one": 1}]
    fields = logged["/meta-tables/execute-operation/"]
    assert FIELDS | PHASES <= fields.keys()
    assert all(fields[name] > 0 for name in PHASES)
    # The caller's database identity is read from the catalog on every request.
    assert fields["db_statements"] >= 2 and fields["db_ms"] > 0
    # A read ends its catalog transaction with a commit too (MetaTables #207).
    assert 0 < fields["commit_ms"] <= fields["execution_ms"]


def test_phases_partition_the_time_they_cover():
    with request_timing.recording() as timings:
        with request_timing.phase("outer"):
            time.sleep(0.02)
            with request_timing.phase("inner"):
                time.sleep(0.05)
            time.sleep(0.02)
        with request_timing.phase("inner"):
            time.sleep(0.01)
    assert 0.035 <= timings.phases["outer"] < 0.055
    assert 0.06 <= timings.phases["inner"] < 0.09
    assert timings.open_phases == []
    with request_timing.phase("outside"):  # no request: nothing to count
        pass
    assert {"outer_ms", "inner_ms"} <= timings.log_fields().keys()


def test_thread_wait_grows_while_every_route_thread_is_busy(tmp_path):
    from fastapi.testclient import TestClient

    from metatables.api.app.main import create_app
    from metatables.api.app.runtime import RuntimeConfig

    path = tmp_path / "configuration.yaml"
    path.write_text(yaml.safe_dump({"serving": {"concurrency": 1}}))
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=path))
    entered, release = threading.Event(), threading.Event()

    @app.get("/hold")
    def hold():
        request_timing.thread_started()
        entered.set()
        release.wait(5)

    @app.get("/next")
    def next_request():
        request_timing.thread_started()

    launcher = Launcher(app)
    with TestClient(launcher) as http:
        holder = threading.Thread(target=http.get, args=("/hold",))
        holder.start()
        assert entered.wait(5)
        threading.Timer(0.3, release.set).start()
        assert http.get("/next").status_code == 200
        holder.join(5)
    assert launcher.fields["/next"]["thread_wait_ms"] >= 250
    assert launcher.fields["/hold"]["thread_wait_ms"] < 250


@pytest.fixture
def deadline():
    token = operation_deadline.set(time.monotonic() + 5)
    yield
    operation_deadline.reset(token)


def test_connection_wait_grows_while_a_server_pool_is_at_its_cap(deadline):
    pool = ServerPool(1)
    held = pool.acquire("a", lambda: (object(), lambda: None))
    threading.Timer(0.2, lambda: pool.release(held, reuse=True)).start()
    with request_timing.recording() as timings:
        lease = pool.acquire("b", lambda: (object(), lambda: None))
    pool.release(lease, reuse=False)
    assert timings.connection_wait >= 0.15
    assert timings.database == 0


def test_connection_wait_grows_while_the_catalog_pool_is_at_its_cap(tmp_path):
    connection_pool.configure(1)
    engine = connection_pool.limit_catalog_pool(sa.create_engine(f"sqlite:///{tmp_path / 'c.sqlite'}"))
    held = engine.connect()
    threading.Timer(0.2, held.close).start()
    with request_timing.recording() as timings:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    engine.dispose()
    assert timings.connection_wait >= 0.15


def test_database_time_adds_up_across_statements(tmp_path):
    request_timing.time_statements()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'd.sqlite'}")
    sa.event.listen(engine, "connect", lambda connection, record: connection.create_function(
        "pause", 1, lambda seconds: time.sleep(seconds) or 0))
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT pause(0.01)")  # outside a request: not counted
        with request_timing.recording() as timings:
            for _ in range(3):
                connection.exec_driver_sql("SELECT pause(0.05)")
            with pytest.raises(sa.exc.OperationalError):
                connection.exec_driver_sql("SELECT * FROM missing")
            failed = timings.database
            # Raw driver calls, such as caller SQL fetches, count through database_time.
            request_timing.database_time(time.sleep)(0.05)
    engine.dispose()
    assert 0.15 <= failed < 1
    assert timings.database >= failed + 0.05 and timings.statement_started is None
    assert timings.log_fields()["db_ms"] == round(timings.database * 1000, 3)


@pytest.fixture
def advance(monkeypatch):
    """A clock that moves only when the test moves it."""
    now = [0.0]
    monkeypatch.setattr(request_timing, "_clock", lambda: now[0])

    def advance(seconds):
        now[0] += seconds

    return advance


class CatalogSession(sa.orm.Session):
    """A catalog session whose lock statements take ``seconds`` and answer ``waited``."""

    def answers(self, advance, seconds, *, waited=None, error=None):
        self.advance, self.seconds, self.waited, self.error = advance, seconds, waited, error
        self.sent = []
        return self

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if "sql_security_state" not in sql:
            return None  # the lock timeout
        self.sent.append(sql)
        self.advance(self.seconds)
        if self.error is not None:
            raise self.error
        row = SimpleNamespace(ready=True, pending=False, user_uid=None, lock_seconds=self.waited)
        return SimpleNamespace(all=lambda: [(1,)], scalar=lambda: self.waited, first=lambda: row)


@pytest.fixture
def catalog(tmp_path):
    request_timing.time_statements()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'lock.sqlite'}")
    with CatalogSession(engine) as session:
        yield session
    engine.dispose()


def lock_fields(timings):
    return {name: value for name, value in timings.log_fields().items() if name.startswith("catalog_lock")}


def test_an_admission_held_up_by_the_catalog_lock_differs_from_a_slow_one(catalog, advance):
    """Both take 3.2 seconds; only the server can tell the wait for the lock (#207)."""
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    access, logged = PostgreSQLAccess(SimpleNamespace(source=None)), []
    for waited in (Decimal("3.0"), Decimal("0.0")):
        catalog.answers(advance, 3.2, waited=waited)
        with request_timing.recording() as timings, request_timing.phase("resolution"):
            access.guard_shared(catalog, SimpleNamespace(user_uid=uuid4()), write=False)
        assert len(catalog.sent) == 1  # no statement of its own
        logged.append(timings.log_fields())
    blocked, slow = logged
    assert blocked["resolution_ms"] == slow["resolution_ms"] == 3200
    assert (blocked["catalog_lock_wait_ms"], slow["catalog_lock_wait_ms"]) == (3000, 0)
    assert "catalog_lock_hold_ms" not in blocked  # a shared lock holds no one else off


@pytest.mark.parametrize(("engine", "expected"), [
    ("postgresql", 3000), ("timescale_db", 3000),  # the server's own measure
    ("mysql", 3200), ("mssql", 3200),  # the client's, round trip included
])
def test_every_hosted_engine_reports_its_lock_wait_and_exclusive_hold(catalog, advance, engine, expected):
    from metatables.api.backend.backends.registry import engine_descriptor

    locks = engine_descriptor(engine).catalog
    catalog.answers(advance, 3.2, waited=Decimal("3.0"))
    with request_timing.recording() as shared, catalog.begin():
        locks.lock_shared(catalog)
        advance(5)
    assert lock_fields(shared) == {"catalog_lock_wait_ms": expected}
    with request_timing.recording() as exclusive, catalog.begin():
        locks.lock(catalog)
        advance(5)
    assert lock_fields(exclusive) == {"catalog_lock_wait_ms": expected, "catalog_lock_hold_ms": 5000}
    assert len(catalog.sent) == 2


@pytest.mark.parametrize("end", ["commit", "rollback", "close"])
def test_the_lock_is_held_from_its_first_taking_until_the_transaction_ends(catalog, advance, end):
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog

    catalog.answers(advance, 1, waited=Decimal("0.25"))
    with request_timing.recording() as timings:
        catalog.begin()
        PostgreSQLCatalog().lock(catalog)
        with catalog.begin_nested():  # a savepoint's end releases nothing taken before it
            advance(2)
        assert timings.catalog_lock_hold is None
        PostgreSQLCatalog().lock(catalog)  # as the permission refresh does before a commit
        advance(4)
        getattr(catalog, end)()
        advance(8)
    assert lock_fields(timings) == {"catalog_lock_wait_ms": 500, "catalog_lock_hold_ms": 7000}


def test_grants_published_after_the_commit_are_not_lock_hold(catalog, advance):
    """MySQL publishes them once the lock is released, in a transaction that counts its own."""
    from metatables.api.backend.backends import access  # noqa: F401  registers the publication
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog

    catalog.answers(advance, 0, waited=0)
    published = []
    catalog.info["sql_deferred_access"] = SimpleNamespace(
        finish_pending=lambda bind: (advance(9), published.append(bind)))
    with request_timing.recording() as timings, catalog.begin():
        PostgreSQLCatalog().lock(catalog)
        advance(2)
    assert published and timings.log_fields()["catalog_lock_hold_ms"] == 2000


def test_mysql_grant_publication_counts_the_lock_it_takes_again(tmp_path, monkeypatch, advance):
    from metatables.api.backend.backends.hosted_access import MySQLAccess
    from metatables.api.backend.persistence.models import Base, SQLSecurityState

    request_timing.time_statements()
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'grants.sqlite'}")
    Base.metadata.create_all(engine)
    with sa.orm.Session(engine) as session:
        session.add(SQLSecurityState(id=1, ready=True, pending=True, manifest={}))
        session.commit()
    monkeypatch.setattr(MySQLAccess, "apply", lambda self, *args, **kwargs: advance(9))
    with request_timing.recording() as timings:
        MySQLAccess(SimpleNamespace(source=None)).finish_pending(engine)
    engine.dispose()
    assert lock_fields(timings) == {"catalog_lock_wait_ms": 0, "catalog_lock_hold_ms": 9000}


def test_a_lock_attempt_that_fails_counts_as_wait_and_never_as_hold(catalog, advance):
    """The lock timeout, or the client's cancellation, ends the statement with an error."""
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    refused = sa.exc.OperationalError("lock", {}, Exception("canceling statement due to lock timeout"))
    for take in (PostgreSQLCatalog().lock,
                 lambda session: PostgreSQLAccess(SimpleNamespace(source=None)).guard_shared(
                     session, SimpleNamespace(user_uid=uuid4()), write=False)):
        catalog.answers(advance, 6, error=refused)
        with request_timing.recording() as timings:
            catalog.begin()
            with pytest.raises(sa.exc.OperationalError):
                take(catalog)
            catalog.rollback()
        assert lock_fields(timings) == {"catalog_lock_wait_ms": 6000}


def test_lock_timings_stay_with_their_request(catalog, advance):
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog

    catalog.answers(advance, 1, waited=Decimal("0.5"))
    with catalog.begin():  # no request: nothing to count
        PostgreSQLCatalog().lock(catalog)
        assert request_timing._LOCK_HELD not in catalog.info
    with request_timing.recording() as unlocked:
        advance(1)
    assert lock_fields(unlocked) == {}
    # A route call made inside a request, such as an MCP tool's, adds to it.
    with request_timing.recording() as outer:
        for _ in range(2):
            with request_timing.recording(), catalog.begin():
                PostgreSQLCatalog().lock(catalog)
                advance(3)
    assert lock_fields(outer) == {"catalog_lock_wait_ms": 1000, "catalog_lock_hold_ms": 6000}


class SlowCommits(sqlite3.Connection):
    """Each commit takes ``seconds`` and then raises ``error``, if any."""

    advance, seconds, error = None, 0, None

    def commit(self):
        self.advance(self.seconds)
        if self.error is not None:
            raise self.error
        super().commit()


@pytest.fixture
def slow(tmp_path, advance):
    """Opens engines whose connecting, statements and commits take the given seconds."""
    request_timing.time_statements()
    connection_pool.configure(1)
    opened = []

    def engine(*, connecting=0, commit=0, error=None):
        factory = type("Slow", (SlowCommits,), dict(
            advance=staticmethod(advance), seconds=commit, error=error))
        engine = connection_pool.limit_catalog_pool(sa.create_engine(
            f"sqlite:///{tmp_path / 'slow.sqlite'}", connect_args={"factory": factory}))

        @sa.event.listens_for(engine, "connect")
        def connected(connection, record):
            advance(connecting)
            connection.create_function("pause", 1, lambda seconds: advance(seconds) or 0)

        opened.append(engine)
        return engine

    yield engine
    for each in opened:
        each.dispose()


@pytest.mark.parametrize("cause", ["connection_wait_ms", "catalog_lock_wait_ms", "db_ms", "commit_ms"])
def test_equally_slow_requests_differ_in_the_field_of_their_cause(slow, advance, cause):
    """Each takes seven seconds, four of them in one place (#207)."""
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog

    fields = ["connection_wait_ms", "catalog_lock_wait_ms", "db_ms", "commit_ms"]
    connecting, lock, query, commit = [4 if field == cause else 1 for field in fields]
    with CatalogSession(slow(connecting=connecting, commit=commit)) as session:
        session.answers(advance, lock, waited=lock)
        with request_timing.recording() as timings:
            started = request_timing._clock()
            session.connection()
            PostgreSQLCatalog().lock_shared(session)
            session.connection().exec_driver_sql(f"SELECT pause({query})").all()
            session.commit()
            assert request_timing._clock() - started == 7
    logged = timings.log_fields()
    assert {field: logged[field] for field in fields} == {
        field: 4000 if field == cause else 1000 for field in fields}


def test_commits_add_up_and_leave_the_statement_fields_alone(slow):
    with sa.orm.Session(slow(commit=2)) as session:
        session.connection().exec_driver_sql("SELECT 1").all()
        session.commit()  # outside a request: not counted
        with request_timing.recording() as timings:
            for _ in range(3):
                session.connection().exec_driver_sql("SELECT pause(1)").all()
                session.commit()
            session.commit()  # no transaction is open, so nothing is sent
            with session.begin_nested():  # nor does a savepoint's end commit
                pass
            session.rollback()
    fields = timings.log_fields()
    assert (fields["commit_ms"], fields["db_ms"], fields["db_statements"]) == (6000, 3000, 3)
    with request_timing.recording() as outer:
        for seconds in (1, 2):  # a route call made inside a request, such as an MCP tool's
            with request_timing.recording(), slow(commit=seconds).begin() as connection:
                connection.exec_driver_sql("SELECT 1").all()
    assert outer.log_fields()["commit_ms"] == 3000


def test_a_request_that_only_rolls_back_logs_no_commit(slow):
    with request_timing.recording() as timings, sa.orm.Session(slow(commit=2)) as session:
        session.connection().exec_driver_sql("SELECT pause(1)").all()
        session.rollback()
    assert timings.log_fields()["db_ms"] == 1000 and "commit_ms" not in timings.log_fields()


def test_a_commit_that_fails_counts_in_full(slow):
    with request_timing.recording() as timings, sa.orm.Session(
            slow(commit=6, error=sqlite3.OperationalError("disk I/O error"))) as session:
        session.connection().exec_driver_sql("SELECT 1").all()
        with pytest.raises(sa.exc.OperationalError):
            session.commit()
    assert timings.log_fields()["commit_ms"] == 6000 and timings.statement_started is None


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("engine", ["postgresql", "timescale_db", "mysql", "mssql", "sqlite"])
def test_caller_sql_counts_its_commit_on_every_engine(tmp_path, monkeypatch, advance, engine, fails):
    """Caller SQL commits on the driver's own connection, outside SQLAlchemy."""
    from contextlib import contextmanager

    import psycopg

    from metatables.api.backend.backends import connection_pool as pools
    from metatables.api.backend.backends import sqlite_access
    from metatables.api.backend.backends.adapters import postgresql_connection
    from metatables.api.backend.backends.contracts import SQLExecutionError
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        RuntimeDataSource,
        SQLiteConnectionSettings,
    )

    def commit():
        advance(2)
        if fails:
            raise psycopg.OperationalError("connection lost")

    driver = SimpleNamespace(commit=commit, rollback=lambda: None, close=lambda: None, closed=False, is_valid=True)
    settings = SQLiteConnectionSettings(tmp_path / "tables.sqlite") if engine == "sqlite" else ConnectionSettings(
        host="db.example.test", port=5432, database_name="analytics", database_user="metatables",
        password="owner-password", ssl_mode="require", default_schema="public",
        default_charset=None, connection_timezone=None, tls_ca_certificate=None,
        tls_client_certificate=None, tls_client_key=None)
    access = backend_for(RuntimeDataSource(
        uid=uuid4(), class_type=engine, status="AVAILABLE", storage_access_mode="read_write",
        connection=settings)).access

    @contextmanager
    def session(*args, **kwargs):
        yield driver

    monkeypatch.setattr(postgresql_connection, "login_session", session)
    monkeypatch.setattr(pools, "pooled_engine", lambda *args, **kwargs: SimpleNamespace(raw_connection=lambda: driver))
    monkeypatch.setattr(type(access), "configure", lambda *args, **kwargs: None, raising=False)
    if engine == "sqlite":
        raw = sqlite3.connect(settings.path, isolation_level=None, factory=type("Slow", (SlowCommits,), dict(
            advance=staticmethod(advance), seconds=2,
            error=sqlite3.OperationalError("disk I/O error") if fails else None)))
        monkeypatch.setattr(sqlite_access.sqlite3, "connect", lambda *args, **kwargs: raw)
    identity = SimpleNamespace(role="caller", password="caller-password", readable=(), writable=())
    with request_timing.recording() as timings, request_timing.phase("execution"):
        try:
            with access.connection(identity, write=True, timeout=1000):
                advance(1)
        except (SQLExecutionError, sqlite3.OperationalError) as exc:
            assert fails and (engine == "sqlite" or exc.code == "sql_write_outcome_unknown")
        else:
            assert not fails
    fields = timings.log_fields()
    assert (fields["commit_ms"], fields["execution_ms"]) == (2000, 3000)
    assert fields["db_ms"] == fields["db_statements"] == 0


def test_table_sessions_count_their_commits(tmp_path, advance):
    """Time-index inserts, deletes and table changes commit on these connections."""
    from psycopg2 import InterfaceError, OperationalError

    from metatables.api.backend.backends.adapters.postgresql_connection import RestrictedConnection
    from metatables.api.backend.backends.adapters.sqlite_connection import SQLiteConnection

    class Unconnected(RestrictedConnection):
        def __init__(self):
            with pytest.raises(OperationalError):
                super().__init__(f"host={tmp_path}")  # no server's socket is there

    with request_timing.recording() as timings:
        with pytest.raises(InterfaceError, match="closed"):
            Unconnected().commit()
    assert timings.log_fields()["commit_ms"] == 0
    with request_timing.recording() as timings:
        SQLiteConnection(SimpleNamespace(commit=lambda: advance(2))).commit()
    assert timings.log_fields()["commit_ms"] == 2000


def test_table_session_cursors_count_their_database_calls(monkeypatch):
    from psycopg2.extras import RealDictCursor

    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        RuntimeDataSource,
    )

    class Cursor:
        def execute(self, statement):
            time.sleep(0.02)

        def fetchone(self):
            time.sleep(0.02)

    timed = adapter._timed_cursor(Cursor)
    assert adapter._timed_cursor(Cursor) is timed
    assert issubclass(adapter._timed_cursor(RealDictCursor), RealDictCursor)
    with request_timing.recording() as timings:
        cursor = timed()
        cursor.execute("SELECT 1")
        cursor.fetchone()
    assert timings.database >= 0.04

    # Every table session, the caller's restricted one included, times its cursors.
    assert issubclass(adapter.RestrictedConnection, adapter.TimedConnection)
    opened = []
    monkeypatch.setattr(adapter.psycopg2, "connect", lambda **params: opened.append(params) or
                        SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("psycopg2.extras.register_uuid", lambda **kwargs: None)
    settings = ConnectionSettings(
        host="db.example.test", port=5432, database_name="analytics", database_user="metatables",
        password="owner-password", ssl_mode="require", default_schema="public",
        default_charset=None, connection_timezone=None, tls_ca_certificate=None,
        tls_client_certificate=None, tls_client_key=None)
    source = RuntimeDataSource(uid=uuid4(), class_type="postgresql", status="AVAILABLE",
                               storage_access_mode="read_write", connection=settings)
    with adapter.open_postgresql_connection(source, access="read", operation="probe", connect_timeout=3):
        pass
    assert opened[0]["connection_factory"] is adapter.TimedConnection


def test_a_route_call_inside_a_request_adds_to_it():
    with request_timing.recording() as outer:
        with request_timing.recording() as inner:
            request_timing.thread_started()
            request_timing.database_time(time.sleep)(0.01)
    assert outer.database == inner.database >= 0.01
    assert outer.thread_wait == inner.thread_wait


def test_admission_and_the_catalog_session_mark_the_first_route_thread_step():
    from metatables.api.app.auth.boundary import admit_request
    from metatables.api.app.auth.local_actor import catalog_session

    config = SimpleNamespace(local_mode=True, developer_mode=False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        runtime=SimpleNamespace(config=config, identity=None))))
    with request_timing.recording() as admitted:
        with pytest.raises(HTTPException):
            admit_request(request)
    with request_timing.recording() as opened:
        with pytest.raises(HTTPException):
            next(catalog_session(None))
    assert admitted.thread_wait is not None and opened.thread_wait is not None


def test_data_requests_log_their_admission_wait():
    from metatables.api.app.transfer import TransferMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        pass

    scope = {"type": "http", "path": "/meta-tables/run-query/", "state": {}}
    asyncio.run(TransferMiddleware(app)(scope, receive, send))
    assert scope["state"]["platform_log_fields"]["data"]["admission_wait_ms"] >= 0


class FakeSession:
    def __init__(self, engine, rows=(), maximum="100"):
        self.engine, self.rows, self.maximum, self.executed = engine, rows, maximum, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_bind(self):
        return self.engine

    def connection(self):
        return self

    def execute(self, statement):
        self.executed.append(str(statement))
        if "pg_stat_activity" in str(statement):
            return iter(self.rows)
        return SimpleNamespace(scalar=lambda: self.maximum)


def postgresql(pool=None):
    return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), pool=pool)


def test_the_connection_count_reports_states_and_never_identities():
    from metatables.api.app.connection_count import (
        COUNT,
        connection_count_message,
        count_connections,
    )

    session = FakeSession(postgresql(), rows=[("active", 2), ("idle", 5), ("unknown", 3),
                                              ("idle in transaction (aborted)", 1)])
    counts, maximum = count_connections(lambda: session)
    assert session.executed[0] == "SET LOCAL statement_timeout = 1000"
    assert connection_count_message(counts, maximum) == (
        "database_connections total=11 max_connections=100 active=2 idle=5 "
        "idle_in_transaction_aborted=1 unknown=3")
    # Only states and counts are selected: no role, user, address or query.
    for column in ("usename", "usesysid", "client_addr", "query", "application_name"):
        assert column not in str(COUNT)


def test_the_connection_count_skips_other_engines_and_a_busy_catalog_pool(tmp_path):
    from metatables.api.app.connection_count import count_connections

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'c.sqlite'}")
    assert count_connections(sa.orm.sessionmaker(engine)) is None
    engine.dispose()
    pool = sa.pool.QueuePool(lambda: sqlite3.connect(":memory:"), pool_size=1, max_overflow=0)
    busy = pool.connect()
    session = FakeSession(postgresql(pool), rows=[("active", 1)])
    assert count_connections(lambda: session) is None and session.executed == []
    busy.close()


def test_a_failed_connection_count_is_logged_without_details(caplog):
    from metatables.api.app.connection_count import log_connection_count

    def unavailable():
        raise RuntimeError('password authentication failed for user "mt_alice"')

    with caplog.at_level(logging.INFO, logger="metatables.connections"):
        log_connection_count(unavailable)
        log_connection_count(lambda: None)  # no active catalog yet
    assert [record.getMessage() for record in caplog.records] == [
        "database_connections unavailable: RuntimeError"]
