"""Database connections reused within a cap per server (ADR 0022).

A pod holds at most T connections to one database server, idle or in use, where T
is ``serving.concurrency``. A connection is reused only under the key it was opened
with, a digest of the login, its credential and every connection setting, so
another role, or the same role after its password changes, never receives it. A
use that errors, is cancelled or leaves its result unread closes the connection;
any other use resets it before the next one.

Raw driver connections lease from a ``ServerPool`` directly. SQLAlchemy engines,
one per (DataSource, login), lease through ``ServerBoundPool``.
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256

from sqlalchemy.pool import Pool, QueuePool

from metatables.api import request_timing
from metatables.api.backend.backends.contracts import SQLExecutionError

logger = logging.getLogger(__name__)

# ADR 0022's starting values; a load test against development replaces them.
DEFAULT_CONCURRENCY = 20
IDLE_TIMEOUT_SECONDS = 60.0
MAXIMUM_AGE_SECONDS = 30 * 60.0
SWEEP_SECONDS = 10.0
# Every connection to the server stayed busy until the deadline. No statement ran,
# so the request is safe to retry (HTTP 503).
CONNECTIONS_BUSY = "database_connections_busy"


def connection_key(*parts):
    """A digest of everything a connection is opened with, its credential included."""
    return sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()


def request_cancelled():
    """True once the client of the current request disconnected (ADR 0012)."""
    from metatables.contracts.transfer import operation_cancellation

    scope = operation_cancellation.get()
    return scope is not None and scope.cancelled


@dataclass(eq=False)
class Lease:
    key: str
    connection: object
    close: object = field(repr=False)
    opened: float
    idle_since: float = 0.0
    reused: bool = False
    # Cleared when this use must close the connection instead of returning it.
    reusable: bool = True


class ServerPool:
    """The connections one process holds to one database server."""

    def __init__(self, capacity, *, idle_timeout=IDLE_TIMEOUT_SECONDS,
                 maximum_age=MAXIMUM_AGE_SECONDS, clock=time.monotonic):
        self.capacity, self.idle_timeout, self.maximum_age = capacity, idle_timeout, maximum_age
        self.clock = clock
        self.lock = threading.Condition()
        self.idle = []  # least recently used first
        self.open = 0  # idle, in use, opening or closing
        self.counts = defaultdict(int)

    def count(self, key):
        with self.lock:
            return self.counts.get(key, 0)

    @request_timing.connection_wait
    def acquire(self, key, connect, *, reuse=True):
        """Take ``key``'s most recently used idle connection, or open one within the cap.

        ``connect()`` returns the new connection and the function that closes it.
        ``reuse=False`` opens a new connection and closes ``key``'s idle ones.
        When the cap is full the least recently used idle connection closes; with
        none idle, this waits within the request deadline.
        """
        from metatables.contracts.transfer import remaining_seconds

        deadline = None
        while True:
            with self.lock:
                doomed = self._expired()
                if not doomed and not reuse:
                    # A connection of this key died while idle; its idle peers likely did too.
                    doomed, reuse = [lease for lease in self.idle if lease.key == key], True
                if not doomed:
                    lease = next((lease for lease in reversed(self.idle) if lease.key == key), None)
                    if lease is not None:
                        self.idle.remove(lease)
                        lease.reused = lease.reusable = True
                        return lease
                    if self.open < self.capacity:
                        self.open += 1
                        self.counts[key] += 1
                        break
                    if self.idle:
                        doomed = [self.idle[0]]
                if not doomed:
                    if deadline is None:
                        deadline = time.monotonic() + remaining_seconds()
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise SQLExecutionError(code=CONNECTIONS_BUSY)
                    self.lock.wait(left)
                    continue
                for lease in doomed:
                    self.idle.remove(lease)
            self._discard(doomed)
        try:
            connection, close = connect()
        except BaseException:
            with self.lock:
                self._forget(key)
            raise
        return Lease(key, connection, close, opened=self.clock())

    def release(self, lease, *, reuse, reset=None):
        """Keep ``lease`` idle once ``reset`` succeeds, or close it."""
        if reuse and self.clock() - lease.opened < self.maximum_age:
            try:
                if reset is not None:
                    reset(lease.connection)
            except Exception:
                logger.info("Connection reset failed; closing the connection", exc_info=True)
            else:
                with self.lock:
                    if self.open <= self.capacity:
                        lease.idle_since = self.clock()
                        self.idle.append(lease)
                        self.lock.notify_all()
                        return
        self._discard([lease])

    @contextmanager
    def lease(self, key, connect, *, reset=None, prepare=None):
        """Lend ``key``'s connection for one use.

        ``prepare`` applies the use's own settings. When it fails on a reused
        connection, which died while idle, the use moves to a new connection.
        The connection returns through ``reset`` unless the use raised, its
        request was cancelled, or ``discard`` was called on it.
        """
        lease = self.acquire(key, connect)
        if prepare is not None:
            lease = self._prepared(lease, connect, prepare)
        token = id(lease.connection)
        with _registry:
            _leased[token] = lease
        try:
            yield lease.connection
        except BaseException:
            lease.reusable = False
            raise
        finally:
            with _registry:
                _leased.pop(token, None)
            self.release(lease, reuse=lease.reusable and not request_cancelled(), reset=reset)

    def _prepared(self, lease, connect, prepare):
        try:
            prepare(lease.connection)
            return lease
        except BaseException as exc:
            self.release(lease, reuse=False)
            if not (lease.reused and isinstance(exc, Exception)):
                raise
        lease = self.acquire(lease.key, connect, reuse=False)
        try:
            prepare(lease.connection)
        except BaseException:
            self.release(lease, reuse=False)
            raise
        return lease

    def sweep(self):
        """Close idle connections past the idle timeout or maximum age."""
        with self.lock:
            doomed = self._expired()
            for lease in doomed:
                self.idle.remove(lease)
        self._discard(doomed)

    def close_idle(self, key=None):
        with self.lock:
            doomed = [lease for lease in self.idle if key is None or lease.key == key]
            for lease in doomed:
                self.idle.remove(lease)
        self._discard(doomed)

    def _expired(self):
        now = self.clock()
        doomed = [lease for lease in self.idle
                  if now - lease.idle_since >= self.idle_timeout
                  or now - lease.opened >= self.maximum_age]
        # A lowered capacity closes the least recently used idle connections.
        excess = self.open - len(doomed) - self.capacity
        doomed += [lease for lease in self.idle if lease not in doomed][:max(excess, 0)]
        return doomed

    def _discard(self, leases):
        for lease in leases:
            try:
                lease.close()
            except Exception:
                logger.info("Closing a database connection failed", exc_info=True)
        if leases:
            with self.lock:
                for lease in leases:
                    self._forget(lease.key)

    def _forget(self, key):
        """Release a slot; the caller holds the lock."""
        self.open -= 1
        self.counts[key] -= 1
        if not self.counts[key]:
            del self.counts[key]
        self.lock.notify_all()


_registry = threading.Lock()
_capacity = DEFAULT_CONCURRENCY
_pools = {}
_leased = {}
_engines = {}
_sweeper = None


def configure(concurrency):
    """Set T, the cap per database server; the app applies ``serving.concurrency``."""
    global _capacity
    with _registry:
        _capacity = concurrency
        pools = list(_pools.values())
    for pool in pools:
        with pool.lock:
            pool.capacity = concurrency
            pool.lock.notify_all()


def concurrency():
    return _capacity


def server_pool(host, port):
    """The process's pool for one database server."""
    global _sweeper
    with _registry:
        pool = _pools.get((host, port))
        if pool is None:
            pool = _pools[(host, port)] = ServerPool(_capacity)
        if _sweeper is None:
            _sweeper = threading.Thread(target=_sweep_forever, name="metatables-connections", daemon=True)
            _sweeper.start()
            # CLI and Job processes also lease; log their idle sessions out at exit.
            atexit.register(close_all)
        return pool


def discard(connection):
    """Close ``connection`` after its current use instead of reusing it.

    Safe from a cancel timer: a cancel can arrive after the statement it targets
    and must never reach the connection's next use.
    """
    with _registry:
        lease = _leased.get(id(connection))
    if lease is not None:
        lease.reusable = False


def sweep():
    with _registry:
        pools = list(_pools.values())
    for pool in pools:
        pool.sweep()
    now = time.monotonic()
    with _registry:
        stale = [key for key, entry in _engines.items()
                 if now - entry.used >= IDLE_TIMEOUT_SECONDS and not entry.server.count(key)]
        entries = [_engines.pop(key) for key in stale]
    for entry in entries:
        entry.close()


def close_all():
    """Close every idle connection and cached engine, at shutdown and between tests."""
    with _registry:
        pools = list(_pools.values())
        entries = list(_engines.values())
        _engines.clear()
    for entry in entries:
        entry.close()
    for pool in pools:
        pool.close_idle()


def _sweep_forever():
    while True:
        time.sleep(SWEEP_SECONDS)
        try:
            sweep()
        except Exception:
            logger.warning("Closing idle database connections failed", exc_info=True)


@dataclass(eq=False)
class _CachedEngine:
    engine: object
    resources: ExitStack
    server: ServerPool
    used: float

    def close(self):
        try:
            self.engine.dispose()
        finally:
            self.resources.close()


def pooled_engine(source, catalog, *, reuse=True):
    """One engine per (DataSource, login); its connections count against the server's cap.

    The engine owns its TLS files until it is evicted. ``reuse=False`` closes each
    connection after its use; it still counts against the cap while open.
    """
    settings = source.connection
    key = connection_key("sqlalchemy", source.class_type, source.uid, asdict(settings), reuse)
    server = server_pool(settings.host, settings.port)
    with _registry:
        entry = _engines.get(key)
        if entry is None:
            resources = ExitStack()
            try:
                engine = catalog.open_engine(source, resources)
                engine.pool = ServerBoundPool.adopt(
                    engine.pool, server=server, key=key,
                    reset=getattr(catalog, "reset_session", None), reuse=reuse,
                )
            except BaseException:
                resources.close()
                raise
            entry = _engines[key] = _CachedEngine(engine, resources, server, 0.0)
        entry.used = time.monotonic()
    return entry.engine


class ServerBoundPool(Pool):
    """A SQLAlchemy pool whose connections are leases from a server's pool."""

    def __init__(self, creator, *, server=None, key=None, reset=None, reuse=True, **kwargs):
        super().__init__(creator, **kwargs)
        self.server, self.key, self.reset, self.reuse = server, key, reset, reuse

    @classmethod
    def adopt(cls, pool, **kwargs):
        """Replace an engine's pool before its first connection, keeping its events."""
        return cls(
            pool._creator, recycle=-1, echo=pool.echo, logging_name=pool._orig_logging_name,
            reset_on_return=pool._reset_on_return, pre_ping=pool._pre_ping,
            _dispatch=pool.dispatch, dialect=pool._dialect, **kwargs,
        )

    def _do_get(self):
        lease = self.server.acquire(self.key, self._open)
        lease.connection.metatables_lease = lease
        return lease.connection

    def _open(self):
        record = self._create_connection()
        return record, record.close

    def _do_return_conn(self, record):
        lease = record.__dict__.pop("metatables_lease", None)
        if lease is None:
            record.close()
            return
        # SQLAlchemy has already rolled back; an invalidated record has no connection.
        reuse = self.reuse and record.dbapi_connection is not None and not request_cancelled()
        self.server.release(lease, reuse=reuse, reset=self._reset)

    def _reset(self, record):
        if self.reset is not None:
            self.reset(record.dbapi_connection)

    def recreate(self):
        return self.adopt(self, server=self.server, key=self.key, reset=self.reset, reuse=self.reuse)

    def dispose(self):
        self.server.close_idle(self.key)

    def status(self):
        return f"ServerBoundPool(open={self.server.count(self.key)})"


class CatalogPool(QueuePool):
    """The catalog's QueuePool. Checking out a connection, its liveness ping included,
    counts as the request's connection wait (issue 47)."""

    connect = request_timing.connection_wait(QueuePool.connect)


def limit_catalog_pool(engine):
    """The catalog pool holds at most T connections, with no overflow, each closed at
    the maximum age (ADR 0022)."""
    pool = engine.pool
    if type(pool) is QueuePool:
        engine.pool = CatalogPool(
            pool._creator, pool_size=_capacity, max_overflow=0, timeout=pool._timeout,
            use_lifo=pool._pool.use_lifo, recycle=MAXIMUM_AGE_SECONDS, echo=pool.echo,
            logging_name=pool._orig_logging_name, reset_on_return=pool._reset_on_return,
            pre_ping=pool._pre_ping, _dispatch=pool.dispatch, dialect=pool._dialect,
        )
        pool.dispose()
    return engine
