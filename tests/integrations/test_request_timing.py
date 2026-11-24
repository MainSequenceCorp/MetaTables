"""Where a hosted request spent its time, in the platform's request log (issue 47)."""

import asyncio
import logging
import sqlite3
import threading
import time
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
