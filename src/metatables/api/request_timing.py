"""Where a hosted request spent its time, for the platform's request log (issue 47).

Each HTTP request carries one ``RequestTimings`` in a context variable. Route
threads run in a copy of the request's context, so they find the same object and
add to it; a value reassigned in a thread would never reach the event loop. At the
end of the request the middleware writes the totals into
``scope["state"]["platform_log_fields"]["data"]``. The platform launcher copies
``platform_log_fields`` into its "HTTP request completed" line, and the platform's
log API returns only its own fields and ``data`` (issue 115). Without the launcher
nobody reads them.

- ``thread_wait_ms``: from the request reaching the routes until its first step
  runs on a route thread (``thread_started``).
- ``connection_wait_ms``: getting database connections: waiting for one under the
  cap, or opening one when none can be reused.
- ``db_ms``: running statements and fetching their rows.
- ``db_statements``: the statements sent, each at least one round trip, so a high
  ``db_ms`` with many statements points at latency to the database (issue 106).
- ``commit_ms``: waiting for transactions to commit, of a request that committed any
  (issue 207). ``db_ms`` and ``db_statements`` leave commits out; the phase around a
  commit counts it too. What a session writes just before its commit is in ``db_ms``.
- ``catalog_lock_wait_ms``: waiting for the catalog lock, shared or exclusive, of a
  request that asked for it (issue 207). ``db_ms`` and the phase around it count it too.
- ``catalog_lock_hold_ms``: how long a request kept the exclusive catalog lock, which
  every other request that needs the lock waits for. It overlaps every other field.
- ``<phase>_ms``: the steps a route names with ``phase()`` (issue 106): caller
  ``admission``, ``resolution`` of the DataSource and the caller's database
  identity, ``execution`` of the caller's SQL and ``serialization`` of the
  response. Phases do not overlap: a nested phase pauses the enclosing one. Each
  phase includes its own database time, which ``db_ms`` also counts.
"""

from __future__ import annotations

import functools
import time
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

_clock = time.perf_counter


class RequestTimings:
    """Seconds one request spent waiting, in the database and in each named phase."""

    __slots__ = ("arrived", "thread_wait", "connection_wait", "database", "statement_started",
                 "statements", "commit", "catalog_lock_wait", "catalog_lock_hold", "phases", "open_phases")

    def __init__(self):
        self.arrived = _clock()
        self.thread_wait = None  # set by the request's first step on a route thread
        self.connection_wait = 0.0
        self.database = 0.0
        self.statement_started = None
        self.statements = 0
        self.commit = None  # set once the request commits a transaction
        self.catalog_lock_wait = None  # set once the request asks for the catalog lock
        self.catalog_lock_hold = None  # set once a transaction that held it exclusively ends
        self.phases = {}
        self.open_phases = []  # [name, running since] of each phase entered, innermost last

    def absorb(self, other):
        """Add a route call made inside this request, such as an MCP tool's."""
        self.thread_wait = (self.thread_wait or 0.0) + (other.thread_wait or 0.0)
        self.connection_wait += other.connection_wait
        self.database += other.database
        self.statements += other.statements
        for field in ("commit", "catalog_lock_wait", "catalog_lock_hold"):
            if (seconds := getattr(other, field)) is not None:
                self.add(field, seconds)
        for name, seconds in other.phases.items():
            self.phases[name] = self.phases.get(name, 0.0) + seconds

    def add(self, field, seconds):
        setattr(self, field, (getattr(self, field) or 0.0) + seconds)

    def log_fields(self):
        optional = {"commit_ms": self.commit,
                    "catalog_lock_wait_ms": self.catalog_lock_wait,
                    "catalog_lock_hold_ms": self.catalog_lock_hold}
        return {
            "thread_wait_ms": milliseconds(self.thread_wait or 0.0),
            "connection_wait_ms": milliseconds(self.connection_wait),
            "db_ms": milliseconds(self.database),
            "db_statements": self.statements,
            **{name: milliseconds(seconds) for name, seconds in optional.items() if seconds is not None},
            **{f"{name}_ms": milliseconds(seconds) for name, seconds in self.phases.items()},
        }


_current: ContextVar[RequestTimings | None] = ContextVar("metatables_request_timings", default=None)


def milliseconds(seconds):
    return round(seconds * 1000, 3)


@contextmanager
def recording():
    """Time the code inside as one request."""
    timings, parent = RequestTimings(), _current.get()
    token = _current.set(timings)
    try:
        yield timings
    finally:
        _current.reset(token)
        if parent is not None:
            parent.absorb(timings)


def thread_started():
    """Mark the request's first step on a route thread; later calls change nothing."""
    timings = _current.get()
    if timings is not None and timings.thread_wait is None:
        timings.thread_wait = _clock() - timings.arrived


@contextmanager
def phase(name):
    """Count the code inside toward the request's ``<name>_ms``.

    An enclosing phase pauses until this one ends, so phases add up to no more
    than the request's duration. Outside a request this does nothing.
    """
    timings = _current.get()
    if timings is None:
        yield
        return
    started = _clock()
    if timings.open_phases:
        _add_phase(timings, timings.open_phases[-1], started)
    entry = [name, started]
    timings.open_phases.append(entry)
    try:
        yield
    finally:
        ended = _clock()
        timings.open_phases.remove(entry)
        _add_phase(timings, entry, ended)
        if timings.open_phases:
            timings.open_phases[-1][1] = ended


def _add_phase(timings, entry, now):
    name, since = entry
    timings.phases[name] = timings.phases.get(name, 0.0) + now - since


def _measured(field, *, counted=False):
    def decorate(function):
        @functools.wraps(function)
        def measured(*args, **kwargs):
            timings = _current.get()
            if timings is None:
                return function(*args, **kwargs)
            if counted:
                timings.statements += 1
            started = _clock()
            try:
                return function(*args, **kwargs)
            finally:
                timings.add(field, _clock() - started)
        return measured
    return decorate


# Each call of a decorated function counts toward the current request:
# ``database_statement`` for a driver call that sends a statement, ``database_time``
# for one that only waits on the database, such as fetching rows, and ``commit_time``
# for a driver connection's commit, which succeeds or fails only once it returns.
connection_wait = _measured("connection_wait")
database_time = _measured("database")
database_statement = _measured("database", counted=True)
commit_time = _measured("commit")


# Where a session keeps the request and the time at which it took the exclusive lock.
_LOCK_HELD = "catalog_lock_held"


@contextmanager
def catalog_lock_wait(*, exclusive=None):
    """Count the code inside, the statement that takes the catalog lock, as lock wait.

    That is the client's view, a round trip included. A server that timed the wait
    itself gives it as ``server_seconds`` of the yielded object, which then counts
    instead. An attempt that fails, such as at the lock timeout, counts whole.
    ``exclusive`` is the session that takes the exclusive lock: its hold counts from
    here until that session's transaction ends.
    """
    timings = _current.get()
    wait = SimpleNamespace(server_seconds=None)
    if timings is None:
        yield wait
        return
    started = _clock()
    try:
        yield wait
    finally:
        seconds = wait.server_seconds
        timings.add("catalog_lock_wait",
                    _clock() - started if seconds is None else max(float(seconds), 0.0))
    if exclusive is not None:
        # A transaction that takes the lock again has held it since the first time.
        exclusive.info.setdefault(_LOCK_HELD, (timings, _clock()))


def _transaction_ended(session, transaction):
    if transaction.parent is None and (held := session.info.pop(_LOCK_HELD, None)) is not None:
        timings, since = held
        timings.add("catalog_lock_hold", _clock() - since)


def log_fields(scope):
    """MetaTables' fields in this request's completion log, created when absent.

    They go under the launcher's ``data`` field: the platform's log API drops any
    other field it does not know (issue 115).
    """
    state = scope.setdefault("state", {})
    fields = state.get("platform_log_fields")
    if not isinstance(fields, dict):
        fields = state["platform_log_fields"] = {}
    data = fields.get("data")
    if not isinstance(data, dict):
        data = fields["data"] = {}
    return data


class RequestTimingMiddleware:
    """Records each HTTP request's timings into its completion log fields."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        with recording() as timings:
            try:
                await self.app(scope, receive, send)
            finally:
                log_fields(scope).update(timings.log_fields())


def install(app):
    """Time every request of ``app`` and every SQLAlchemy statement and commit it runs.

    Add it before the other middleware, so it is the innermost: thread wait then
    starts after caller verification and data-request admission.
    """
    time_statements()
    app.add_middleware(RequestTimingMiddleware)


def time_statements():
    """Count every SQLAlchemy statement and commit, on any engine, toward the current
    request, and how long its transactions hold the exclusive catalog lock."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    if not event.contains(Engine, "before_cursor_execute", _statement_started):
        event.listen(Engine, "before_cursor_execute", _statement_started)
        event.listen(Engine, "after_cursor_execute", _statement_finished)
        event.listen(Engine, "handle_error", _statement_failed)
        event.listen(Engine, "commit", _commit_starting)
        # First: another listener publishes grants once the lock is released.
        event.listen(Session, "after_transaction_end", _transaction_ended, insert=True)


# A thread runs one statement at a time, and a request's steps run one after another.
def _statement_started(conn, cursor, statement, parameters, context, executemany):
    timings = _current.get()
    if timings is not None:
        timings.statements += 1
        timings.statement_started = _clock()


def _statement_finished(conn, cursor, statement, parameters, context, executemany):
    timings = _current.get()
    if timings is not None and timings.statement_started is not None:
        timings.database += _clock() - timings.statement_started
        timings.statement_started = None


def _statement_failed(context):
    _statement_finished(None, None, None, None, None, None)


def _commit_starting(conn):
    """SQLAlchemy reports a commit only before it, so time the driver call it makes next.

    Each engine's dialect keeps the timed call. ``setdefault`` keeps it from being timed
    twice when two threads make an engine's first commit at once.
    """
    dialect = conn.engine.dialect
    if "do_commit" not in vars(dialect):
        vars(dialect).setdefault("do_commit", commit_time(dialect.do_commit))
