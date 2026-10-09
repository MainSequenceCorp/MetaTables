"""Where a hosted request spent its time, for the platform's request log (issue 47).

Each HTTP request carries one ``RequestTimings`` in a context variable. Route
threads run in a copy of the request's context, so they find the same object and
add to it; a value reassigned in a thread would never reach the event loop. At the
end of the request the middleware writes the totals into
``scope["state"]["platform_log_fields"]``, which the platform launcher copies into
its "HTTP request completed" line. Without the launcher nobody reads them.

- ``thread_wait_ms``: from the request reaching the routes until its first step
  runs on a route thread (``thread_started``).
- ``connection_wait_ms``: getting database connections: waiting for one under the
  cap, or opening one when none can be reused.
- ``db_ms``: running statements and fetching their rows.
"""

from __future__ import annotations

import functools
import time
from contextlib import contextmanager
from contextvars import ContextVar

_clock = time.perf_counter


class RequestTimings:
    """Seconds one request spent waiting and in the database."""

    __slots__ = ("arrived", "thread_wait", "connection_wait", "database", "statement_started")

    def __init__(self):
        self.arrived = _clock()
        self.thread_wait = None  # set by the request's first step on a route thread
        self.connection_wait = 0.0
        self.database = 0.0
        self.statement_started = None

    def absorb(self, other):
        """Add a route call made inside this request, such as an MCP tool's."""
        self.thread_wait = (self.thread_wait or 0.0) + (other.thread_wait or 0.0)
        self.connection_wait += other.connection_wait
        self.database += other.database

    def log_fields(self):
        return {
            "thread_wait_ms": milliseconds(self.thread_wait or 0.0),
            "connection_wait_ms": milliseconds(self.connection_wait),
            "db_ms": milliseconds(self.database),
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


def _measured(field):
    def decorate(function):
        @functools.wraps(function)
        def measured(*args, **kwargs):
            timings = _current.get()
            if timings is None:
                return function(*args, **kwargs)
            started = _clock()
            try:
                return function(*args, **kwargs)
            finally:
                setattr(timings, field, getattr(timings, field) + _clock() - started)
        return measured
    return decorate


# Each call of a decorated function counts toward the current request.
connection_wait = _measured("connection_wait")
database_time = _measured("database")


def log_fields(scope):
    """The launcher's fields for this request's completion log, created when absent."""
    state = scope.setdefault("state", {})
    fields = state.get("platform_log_fields")
    if not isinstance(fields, dict):
        fields = state["platform_log_fields"] = {}
    return fields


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
    """Time every request of ``app`` and every SQLAlchemy statement it runs.

    Add it before the other middleware, so it is the innermost: thread wait then
    starts after caller verification and data-request admission.
    """
    time_statements()
    app.add_middleware(RequestTimingMiddleware)


def time_statements():
    """Count every SQLAlchemy statement, on any engine, toward the current request."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    if not event.contains(Engine, "before_cursor_execute", _statement_started):
        event.listen(Engine, "before_cursor_execute", _statement_started)
        event.listen(Engine, "after_cursor_execute", _statement_finished)
        event.listen(Engine, "handle_error", _statement_failed)


# A thread runs one statement at a time, and a request's steps run one after another.
def _statement_started(conn, cursor, statement, parameters, context, executemany):
    timings = _current.get()
    if timings is not None:
        timings.statement_started = _clock()


def _statement_finished(conn, cursor, statement, parameters, context, executemany):
    timings = _current.get()
    if timings is not None and timings.statement_started is not None:
        timings.database += _clock() - timings.statement_started
        timings.statement_started = None


def _statement_failed(context):
    _statement_finished(None, None, None, None, None, None)
