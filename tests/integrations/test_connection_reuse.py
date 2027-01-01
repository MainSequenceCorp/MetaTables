"""Reused database connections within a cap per server (ADR 0022)."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
import yaml

from metatables.api.backend.backends import connection_pool
from metatables.api.backend.backends.connection_pool import (
    CONNECTIONS_BUSY,
    ServerPool,
    connection_key,
)
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.integrations.runtime_data_sources import ConnectionSettings
from metatables.contracts.transfer import (
    OperationCancellation,
    operation_cancellation,
    operation_deadline,
)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Opener:
    """Counts the connections a pool opens and closes."""

    def __init__(self):
        self.opened, self.closed = [], []

    def __call__(self, name="connection"):
        def connect():
            connection = SimpleNamespace(name=name, number=len(self.opened))
            self.opened.append(connection)
            return connection, lambda: self.closed.append(connection)
        return connect


def settings(**changes):
    values = dict(
        host="db.example.test", port=5432, database_name="analytics",
        database_user="metatables", password="owner-password", ssl_mode="require",
        default_schema="public", default_charset=None, connection_timezone=None,
        tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None,
    )
    return ConnectionSettings(**{**values, **changes})


@pytest.fixture
def deadline():
    """Bound waits like a data request does (ADR 0012)."""
    def start(seconds):
        token = operation_deadline.set(time.monotonic() + seconds)
        tokens.append(token)
    tokens = []
    yield start
    for token in reversed(tokens):
        operation_deadline.reset(token)


def test_a_connection_is_reused_only_under_its_own_key():
    pool, opener = ServerPool(4), Opener()
    with pool.lease("role-a", opener("a")) as first:
        pass
    with pool.lease("role-b", opener("b")) as other:
        assert other is not first
    with pool.lease("role-a", opener("a")) as again:
        assert again is first
    assert [c.name for c in opener.opened] == ["a", "b"]


def test_the_key_names_the_login_and_its_credential():
    base = dict(host="db", port=5432, user="mt_reader")
    assert connection_key("psycopg", base) == connection_key("psycopg", dict(base))
    assert connection_key("psycopg", base) != connection_key("psycopg", {**base, "user": "mt_writer"})
    # A rotated password derives a new key, so the old session is never handed out.
    assert connection_key("psycopg", {**base, "password": "old"}) != connection_key(
        "psycopg", {**base, "password": "new"})


def test_a_full_cap_closes_the_least_recently_used_idle_connection():
    pool, opener = ServerPool(2), Opener()
    with pool.lease("a", opener("a")):
        pass
    with pool.lease("b", opener("b")):
        pass
    with pool.lease("c", opener("c")) as third:
        assert third.name == "c"
        assert [c.name for c in opener.closed] == ["a"]
        assert pool.open == 2
    with pool.lease("b", opener("b")) as reused:
        assert reused is opener.opened[1]


def test_another_role_never_receives_an_idle_connection_even_at_the_cap():
    pool, opener = ServerPool(1), Opener()
    with pool.lease("owner", opener("owner")) as owner:
        pass
    with pool.lease("caller", opener("caller")) as caller:
        assert caller is not owner
        assert opener.closed == [owner]


def test_a_full_cap_waits_within_the_deadline_then_fails_retryably(deadline):
    pool, opener = ServerPool(1), Opener()
    lease = pool.acquire("a", opener("a"))
    deadline(0.2)
    started = time.monotonic()
    with pytest.raises(SQLExecutionError) as raised:
        pool.acquire("b", opener("b"))
    assert raised.value.code == CONNECTIONS_BUSY
    assert 0.15 <= time.monotonic() - started < 2
    pool.release(lease, reuse=True)


def test_a_waiting_request_takes_the_connection_released_meanwhile(deadline):
    pool, opener = ServerPool(1), Opener()
    lease = pool.acquire("a", opener("a"))
    threading.Timer(0.1, lambda: pool.release(lease, reuse=True)).start()
    deadline(5)
    with pool.lease("b", opener("b")) as connection:
        assert connection.name == "b"
    assert [c.name for c in opener.closed] == ["a"]


def test_errored_discarded_and_cancelled_uses_close_their_connection():
    pool, opener = ServerPool(4), Opener()
    with pytest.raises(RuntimeError):
        with pool.lease("a", opener()) as errored:
            raise RuntimeError("statement failed")
    with pool.lease("a", opener()) as cancelled:
        # A cancel timer marks the connection from another thread.
        thread = threading.Thread(target=connection_pool.discard, args=(cancelled,))
        thread.start()
        thread.join()
    scope = OperationCancellation()
    token = operation_cancellation.set(scope)
    try:
        with pool.lease("a", opener()) as disconnected:
            scope.cancel()
    finally:
        operation_cancellation.reset(token)
    assert opener.closed == [errored, cancelled, disconnected]
    assert pool.open == 0


def test_a_failed_reset_closes_instead_of_reusing():
    pool, opener = ServerPool(4), Opener()

    def reset(connection):
        raise RuntimeError("result still open")

    with pool.lease("a", opener(), reset=reset) as connection:
        pass
    assert opener.closed == [connection]
    assert pool.open == 0


def test_a_reused_connection_that_died_while_idle_moves_the_use_to_a_new_one():
    pool, opener, seen = ServerPool(4), Opener(), []

    def prepare(connection):
        seen.append(connection)
        if connection.number == 0 and len(seen) > 1:
            raise RuntimeError("server closed the connection")

    with pool.lease("a", opener(), prepare=prepare):
        pass
    with pool.lease("a", opener(), prepare=prepare) as connection:
        assert connection.number == 1
    assert opener.closed == [opener.opened[0]]


def test_idle_connections_close_after_the_idle_timeout():
    clock = Clock()
    pool, opener = ServerPool(4, idle_timeout=60, clock=clock), Opener()
    with pool.lease("a", opener()):
        pass
    clock.now = 59
    pool.sweep()
    assert opener.closed == []
    clock.now = 60
    pool.sweep()
    assert opener.closed == opener.opened
    assert pool.open == 0


def test_every_connection_closes_at_its_maximum_age():
    clock = Clock()
    pool, opener = ServerPool(4, idle_timeout=60, maximum_age=1800, clock=clock), Opener()
    for minute in range(0, 30):
        clock.now = minute * 59.0
        with pool.lease("a", opener()):
            pass
    assert len(opener.opened) == 1
    clock.now = 1800
    with pool.lease("a", opener()) as connection:
        assert connection is opener.opened[1]
    assert opener.closed == [opener.opened[0]]


def test_lowering_t_closes_idle_connections_over_the_cap():
    pool, opener = ServerPool(3), Opener()
    leases = [pool.acquire(key, opener(key)) for key in "abc"]
    for lease in leases:
        pool.release(lease, reuse=True)
    pool.capacity = 1
    pool.sweep()
    assert [c.name for c in opener.closed] == ["a", "b"]
    assert pool.open == 1


def test_server_pools_share_t_per_server():
    connection_pool.configure(7)
    pool = connection_pool.server_pool("db.example.test", 5432)
    assert pool is connection_pool.server_pool("db.example.test", 5432)
    assert pool is not connection_pool.server_pool("db.example.test", 5433)
    assert pool.capacity == 7 == connection_pool.concurrency()
    connection_pool.configure(3)
    assert pool.capacity == 3


class FakeSession:
    """A psycopg connection recording what each use sends."""

    def __init__(self, **params):
        from psycopg.pq import TransactionStatus

        self.params, self.closed, self.autocommit = params, False, params.get("autocommit", False)
        self.status = TransactionStatus
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.statements, self.commits, self.cancelled = [], 0, False

    def execute(self, statement, parameters=None, *, prepare=None):
        self.statements.append((statement, parameters, prepare, self.autocommit))
        if statement.startswith("BEGIN"):
            self.info.transaction_status = self.status.INTRANS

    def commit(self):
        self.commits += 1
        self.info.transaction_status = self.status.IDLE

    def close(self):
        self.closed = True

    def cancel_safe(self, timeout):
        self.cancelled = True


@pytest.fixture
def postgresql(monkeypatch):
    from metatables.api.backend.backends.access import ExecutionIdentity
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess

    sessions = []

    def connect(**params):
        sessions.append(FakeSession(**params))
        return sessions[-1]

    monkeypatch.setattr("psycopg.connect", connect)
    source = SimpleNamespace(uid=uuid4(), class_type="postgresql", connection=settings())
    access = PostgreSQLAccess(SimpleNamespace(source=source))

    def identity(role, password="derived"):
        return ExecutionIdentity(uuid4(), role, password, frozenset(), frozenset())

    return SimpleNamespace(access=access, sessions=sessions, identity=identity)


def test_postgresql_sessions_set_their_own_mode_timeout_and_search_path(postgresql):
    reader = postgresql.identity("mt_reader")
    with postgresql.access.connection(reader, write=False, timeout=1500) as first:
        pass
    with postgresql.access.connection(reader, write=True, timeout=900) as second:
        pass
    assert second is first and len(postgresql.sessions) == 1
    assert first.params["user"] == "mt_reader" and "options" not in first.params
    # The session is in autocommit, so each use opens its own transaction: its mode and
    # its transaction-local settings in one string, one round trip, before the caller's
    # statement (MetaTables #115).
    assert first.params["autocommit"] is True
    assert [s for s in first.statements if s[0].startswith("BEGIN")] == [
        ("BEGIN READ ONLY; SET LOCAL statement_timeout = 1500; "
         "SET LOCAL search_path = public, pg_catalog", None, False, True),
        ("BEGIN READ WRITE; SET LOCAL statement_timeout = 900; "
         "SET LOCAL search_path = public, pg_catalog", None, False, True)]
    assert not any("set_config" in s[0] for s in first.statements)
    assert first.commits == 2


def test_postgresql_never_runs_caller_sql_outside_its_transaction(postgresql, monkeypatch):
    def stays_idle(self, statement, parameters=None, *, prepare=None):
        self.statements.append((statement, parameters, prepare, self.autocommit))

    monkeypatch.setattr(FakeSession, "execute", stays_idle)
    with pytest.raises(RuntimeError, match="did not open its transaction"):
        with postgresql.access.connection(postgresql.identity("mt_reader"), write=False, timeout=1000):
            raise AssertionError("the caller's statement must not run")
    session, = postgresql.sessions
    # The session that failed to start is closed, never lent again.
    assert session.closed and session.commits == 0


def test_postgresql_returns_sessions_through_discard_all(postgresql):
    with postgresql.access.connection(postgresql.identity("mt_reader"), write=False, timeout=1000) as session:
        pass
    reset = [s for s in session.statements if s[0] == "DISCARD ALL"]
    # Unprepared, outside a transaction; psycopg keeps no prepared statement to desync.
    assert reset == [("DISCARD ALL", None, False, True)]
    assert session.autocommit is True


def test_postgresql_never_shares_sessions_across_roles_or_credentials(postgresql):
    for identity in (postgresql.identity("mt_reader"), postgresql.identity("mt_writer"),
                     postgresql.identity("mt_reader", password="rotated")):
        with postgresql.access.connection(identity, write=False, timeout=1000):
            pass
    assert [(s.params["user"], s.params["password"]) for s in postgresql.sessions] == [
        ("mt_reader", "derived"), ("mt_writer", "derived"), ("mt_reader", "rotated")]


def test_postgresql_closes_cancelled_and_unread_sessions(postgresql):
    reader = postgresql.identity("mt_reader")
    with postgresql.access.connection(reader, write=False, timeout=1000) as cancelled:
        # The statement finished; a late cancel must still keep this session from reuse.
        postgresql.access.cancel(cancelled, None)
    with postgresql.access.connection(reader, write=False, timeout=1000) as unread:
        postgresql.access.close_result(unread, SimpleNamespace(close=lambda: None), incomplete=True)
    with postgresql.access.connection(reader, write=False, timeout=1000) as fresh:
        pass
    assert cancelled.closed and cancelled.cancelled and unread.closed
    assert len({id(s) for s in (cancelled, unread, fresh)}) == 3
    assert not any(s[0] == "DISCARD ALL" for s in cancelled.statements + unread.statements)


def test_postgresql_tls_files_live_as_long_as_the_session(postgresql):
    postgresql.access.source = postgresql.access.backend.source = SimpleNamespace(
        uid=uuid4(), class_type="postgresql", connection=settings(tls_ca_certificate="ca-pem"))
    with postgresql.access.connection(postgresql.identity("mt_reader"), write=False, timeout=1000) as session:
        path = Path(session.params["sslrootcert"])
    assert path.read_text() == "ca-pem"
    connection_pool.close_all()
    assert session.closed and not path.exists()


class FakeTableSession:
    """A psycopg2 connection for pooled table operations."""

    def __init__(self, **params):
        from psycopg2 import extensions

        self.params, self.closed, self.autocommit, self.executed = params, 0, False, []
        self.status, self.rollbacks = extensions.TRANSACTION_STATUS_IDLE, 0

    def cursor(self):
        session = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, statement):
                session.executed.append((statement, session.autocommit))

        return Cursor()

    def get_transaction_status(self):
        return self.status

    def rollback(self):
        from psycopg2 import extensions

        self.rollbacks += 1
        self.status = extensions.TRANSACTION_STATUS_IDLE

    def close(self):
        self.closed = 1


def test_postgresql_table_operations_reuse_the_login_and_reset_it(monkeypatch):
    from psycopg2 import extensions

    from metatables.api.backend.backends.adapters import postgresql_connection as adapter
    from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource

    sessions = []
    monkeypatch.setattr(adapter.psycopg2, "connect", lambda **p: sessions.append(FakeTableSession(**p)) or sessions[-1])
    monkeypatch.setattr("psycopg2.extras.register_uuid", lambda **kwargs: None)
    source = RuntimeDataSource(uid=uuid4(), class_type="postgresql", status="AVAILABLE",
                               storage_access_mode="read_write", connection=settings())
    caller = SimpleNamespace(role="mt_caller", password="derived")
    from dataclasses import replace
    for _ in range(2):
        with adapter.open_postgresql_connection(source, access="read", operation="read") as connection:
            connection.status = extensions.TRANSACTION_STATUS_INTRANS
    with adapter.open_postgresql_connection(replace(source, execution_identity=caller),
                                            access="read", operation="read") as restricted:
        pass
    with pytest.raises(RuntimeError):
        with adapter.open_postgresql_connection(replace(source, execution_identity=caller),
                                                access="read", operation="read"):
            raise RuntimeError("operation failed")
    owner = sessions[0]
    assert owner is connection and owner.rollbacks == 2
    assert owner.executed == [("SELECT 1", True), ("DISCARD ALL", True)] * 2
    assert restricted.params["connection_factory"] is adapter.RestrictedConnection
    assert restricted.params["user"] == "mt_caller" and owner.params["user"] == "metatables"
    assert len(sessions) == 2 and restricted.closed


class EngineCatalog:
    """Opens SQLite file engines in place of a hosted server's engines."""

    def __init__(self, path):
        self.path, self.opened, self.resets, self.databases = path, [], [], []

    def open_engine(self, source, resources):
        resources.callback(lambda: self.opened.append("tls removed"))
        self.opened.append(source.connection.database_user)
        self.databases.append(source.connection.database_name)
        return sa.create_engine(f"sqlite:///{self.path}")

    def reset_session(self, connection):
        self.resets.append(connection)


def hosted_source(**changes):
    from metatables.api.backend.integrations.runtime_data_sources import RuntimeDataSource

    return RuntimeDataSource(uid=uuid4(), class_type="mysql", status="AVAILABLE",
                             storage_access_mode="read_write", connection=settings(**changes))


def test_one_engine_per_data_source_and_login(tmp_path):
    catalog = EngineCatalog(tmp_path / "server.sqlite")
    from dataclasses import replace

    source = hosted_source()
    engine = connection_pool.pooled_engine(source, catalog)
    assert connection_pool.pooled_engine(source, catalog) is engine
    other = replace(source, connection=settings(database_user="mt_caller"))
    assert connection_pool.pooled_engine(other, catalog) is not engine
    assert catalog.opened == ["metatables", "mt_caller"]
    connection_pool.close_all()
    assert catalog.opened.count("tls removed") == 2


def test_engine_connections_are_reused_reset_and_counted_against_the_cap(tmp_path):
    catalog = EngineCatalog(tmp_path / "server.sqlite")
    engine = connection_pool.pooled_engine(hosted_source(), catalog)
    server = connection_pool.server_pool("db.example.test", 5432)
    with engine.connect() as connection:
        first = connection.connection.dbapi_connection
        assert server.open == 1
    with engine.connect() as connection:
        assert connection.connection.dbapi_connection is first
        connection.invalidate()
    assert catalog.resets == [first]
    assert server.open == 0
    engine.dispose()


def test_login_role_engine_connections_close_after_each_use(tmp_path):
    catalog = EngineCatalog(tmp_path / "server.sqlite")
    engine = connection_pool.pooled_engine(hosted_source(), catalog, reuse=False)
    server = connection_pool.server_pool("db.example.test", 5432)
    with engine.connect() as connection:
        first = connection.connection.dbapi_connection
        assert server.open == 1
    assert server.open == 0 and catalog.resets == []
    with engine.connect() as connection:
        assert connection.connection.dbapi_connection is not first


def test_relational_operations_reuse_only_the_data_sources_own_login(tmp_path):
    from dataclasses import replace

    from metatables.api.backend.backends.relational import MySQLBackend

    catalog = EngineCatalog(tmp_path / "server.sqlite")
    source = hosted_source()
    owner = MySQLBackend(source, SimpleNamespace(catalog=catalog))
    caller = MySQLBackend(
        replace(source, execution_identity=SimpleNamespace(
            role="mt_caller", password="x", readable={("ledger", "account")})),
        SimpleNamespace(catalog=catalog))
    with owner.connection() as connection:
        first = connection.connection.dbapi_connection
    with owner.connection() as connection:
        assert connection.connection.dbapi_connection is first
    with pytest.raises(RuntimeError):
        with owner.connection() as connection:
            raise RuntimeError("operation failed")
    with owner.connection() as connection:
        assert connection.connection.dbapi_connection is not first
    with caller.connection():
        pass
    # Its tables are all in namespaces, and MySQL refuses a login that selects a database it
    # has none in (ADR 0042).
    assert catalog.databases == [source.connection.database_name, None]
    server = connection_pool.server_pool("db.example.test", 5432)
    assert server.open == 1  # the owner's idle connection; the caller's closed


def test_mysql_and_sql_server_caller_sql_never_reuses_a_connection(tmp_path, monkeypatch):
    from metatables.api.backend.backends.hosted_access import MSSQLAccess

    catalog = EngineCatalog(tmp_path / "server.sqlite")
    access = MSSQLAccess(SimpleNamespace(source=hosted_source(), catalog=catalog))
    monkeypatch.setattr(access, "configure", lambda raw, **kwargs: None)
    identity = SimpleNamespace(role="mt_caller", password="derived")
    with access.connection(identity, write=False, timeout=1000) as raw:
        first = raw.dbapi_connection
    with access.connection(identity, write=False, timeout=1000) as raw:
        assert raw.dbapi_connection is not first
    assert connection_pool.server_pool("db.example.test", 5432).open == 0


def test_mysql_reset_releases_table_locks():
    from metatables.api.backend.backends.hosted import MySQLCatalog

    executed = []

    class Connection:
        def cursor(self):
            class Cursor:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def execute(self, statement):
                    executed.append(statement)
            return Cursor()

    MySQLCatalog().reset_session(Connection())
    assert executed == ["DO RELEASE_ALL_LOCKS()"]


def test_the_catalog_pool_holds_at_most_t_connections(tmp_path):
    connection_pool.configure(5)
    engine = connection_pool.limit_catalog_pool(sa.create_engine(f"sqlite:///{tmp_path / 'c.sqlite'}"))
    assert isinstance(engine.pool, sa.pool.QueuePool)
    assert (engine.pool.size(), engine.pool._max_overflow) == (5, 0)
    assert engine.pool._recycle == connection_pool.MAXIMUM_AGE_SECONDS
    engine.dispose()


def test_data_requests_share_t_and_wait_for_a_slot():
    import asyncio

    from metatables.api.app.transfer import TransferMiddleware
    from metatables.contracts.transfer import DEFAULT_LIMITS

    assert DEFAULT_LIMITS.queue_seconds == DEFAULT_LIMITS.deadline_seconds
    connection_pool.configure(2)

    async def scenario():
        entered, release, statuses = [], asyncio.Event(), []

        async def app(scope, receive, send):
            entered.append(scope["path"])
            await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        middleware = TransferMiddleware(app)

        async def request():
            messages = iter([{"type": "http.request", "body": b"{}", "more_body": False}])

            async def receive():
                for message in messages:
                    return message
                await asyncio.Event().wait()  # the client stays connected

            async def send(message):
                if message["type"] == "http.response.start":
                    statuses.append(message["status"])

            await middleware({"type": "http", "path": "/tables/t/run-query/"}, receive, send)

        tasks = [asyncio.create_task(request()) for _ in range(3)]
        # Longer than the former 1 s admission wait, which answered 429.
        await asyncio.sleep(1.2)
        assert (len(entered), statuses) == (2, [])
        release.set()
        await asyncio.gather(*tasks)
        return entered, statuses

    entered, statuses = asyncio.run(scenario())
    assert (len(entered), statuses) == (3, [200, 200, 200])


def test_serving_concurrency_is_declared_and_validated(tmp_path):
    from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION, DeploymentConfiguration

    assert DeploymentConfiguration().serving.concurrency == connection_pool.DEFAULT_CONCURRENCY == 20
    hosted = yaml.safe_load(DEPLOYMENT_CONFIGURATION.read_text())
    assert hosted["serving"] == {"concurrency": 20}
    assert DeploymentConfiguration.load(DEPLOYMENT_CONFIGURATION).serving.concurrency == 20
    for invalid in ({"concurrency": 0}, {"concurrency": "20"}, {"threads": 20}):
        path = tmp_path / "configuration.yaml"
        path.write_text(yaml.safe_dump({"serving": invalid}))
        with pytest.raises(RuntimeError):
            DeploymentConfiguration.load(path)


def test_t_sizes_route_threads_and_server_caps(tmp_path):
    from anyio import to_thread
    from fastapi.testclient import TestClient

    from metatables.api.app.main import create_app
    from metatables.api.app.runtime import RuntimeConfig

    path = tmp_path / "configuration.yaml"
    path.write_text(yaml.safe_dump({"serving": {"concurrency": 7}}))
    app = create_app(RuntimeConfig(local_mode=False, configuration_path=path))

    @app.get("/threads")
    async def threads():
        return to_thread.current_default_thread_limiter().total_tokens

    with TestClient(app) as http:
        assert http.get("/threads").json() == 7
        assert connection_pool.concurrency() == 7


def test_busy_connections_answer_503_with_retry_after():
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from metatables.api.app.main import create_app
    from metatables.api.app.routes.table_sql import _execute

    def busy(**kwargs):
        raise SQLExecutionError(code=CONNECTIONS_BUSY)

    backend = SimpleNamespace(source=None, access=SimpleNamespace(admit_committed=lambda *a, **k: None))
    with pytest.raises(HTTPException) as raised:
        _execute(busy, backend, SimpleNamespace(rollback=lambda: None), None, operation="select")
    assert (raised.value.status_code, raised.value.headers) == (503, {"Retry-After": "1"})
    assert raised.value.detail["code"] == CONNECTIONS_BUSY

    app = create_app()

    @app.get("/busy")
    def route():
        raise SQLExecutionError(code=CONNECTIONS_BUSY)

    response = TestClient(app).get("/busy")
    assert response.status_code == 503 and response.headers["retry-after"] == "1"
    assert response.json()["detail"]["code"] == CONNECTIONS_BUSY
