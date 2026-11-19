"""Bounded, runtime-owned caches for facts obtained through the platform SDK."""

from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock
from time import monotonic

PLATFORM_FACTS_TTL_SECONDS = 60 * 60
# Other pods see a new team grant within this time; the pod that wrote it, and any
# pod checking membership fresh, at once.
GRANT_TEAMS_SECONDS = 60
# Identity type and code repository branch never change for a User.
CALLER_IDENTITY_SECONDS = 24 * 60 * 60


class PlatformCache[K, V]:
    """Share an in-flight lookup; never reuse expired values or failed lookups."""

    def __init__(self, *, ttl: float = PLATFORM_FACTS_TTL_SECONDS,
                 max_entries: int = 1024, clock: Callable[[], float] = monotonic):
        self.ttl = ttl
        self.max_entries = max_entries
        self.clock = clock
        self._values: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._pending: dict[K, Future[V]] = {}
        self._lock = Lock()

    def seed(self, key: K, value: V, *, expires_at: float) -> None:
        """Retain a startup result without extending its original freshness."""
        with self._lock:
            self._store(key, value, expires_at)

    def _store(self, key: K, value: V, expires_at: float) -> None:
        self._values[key] = (expires_at, value)
        self._values.move_to_end(key)
        while len(self._values) > self.max_entries:
            self._values.popitem(last=False)

    def get(self, key: K, load: Callable[[], V]) -> V:
        with self._lock:
            cached = self._values.get(key)
            if cached is not None:
                expires_at, value = cached
                if self.clock() < expires_at:
                    self._values.move_to_end(key)
                    return value
                del self._values[key]
            pending = self._pending.get(key)
            owner = pending is None
            if pending is None:
                pending = self._pending[key] = Future()
        if not owner:
            return pending.result()
        try:
            value = load()
        except BaseException as exc:
            pending.set_exception(exc)
            with self._lock:
                del self._pending[key]
            raise
        with self._lock:
            self._store(key, value, self.clock() + self.ttl)
            del self._pending[key]
        pending.set_result(value)
        return value
