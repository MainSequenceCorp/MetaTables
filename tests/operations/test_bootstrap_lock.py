"""The bootstrap lock survives long runs and a dropped connection (MetaTables #65)."""

import threading

import pytest

from metatables.api.backend.backends.catalog import BootstrapLockLost, HeldLock

RELEASE = "SELECT pg_advisory_unlock(hashtext('metatables:bootstrap'))"


class Connection:
    """Records statements; fails them once dropped, as a closed socket does."""

    def __init__(self):
        self.statements, self.dropped, self.beat = [], False, threading.Event()

    def exec_driver_sql(self, statement):
        self.statements.append(statement)
        if statement == "SELECT 1":
            self.beat.set()
        if self.dropped:
            raise ConnectionError("SSL SYSCALL error: EOF detected")


def test_the_heartbeat_keeps_the_lock_connection_busy_until_release():
    connection = Connection()
    lock = HeldLock(connection, RELEASE, interval=0.01)
    assert connection.beat.wait(5)
    lock.check()
    lock.release()
    assert connection.statements[-1] == RELEASE
    count = len(connection.statements)
    threading.Event().wait(0.05)
    assert len(connection.statements) == count  # No heartbeat after release.


def test_a_lost_connection_fails_the_check_before_commit():
    connection = Connection()
    connection.dropped = True
    lock = HeldLock(connection, RELEASE, interval=0.01)
    assert connection.beat.wait(5)
    lock._heartbeat.join(5)
    with pytest.raises(BootstrapLockLost, match="nothing was committed"):
        lock.check()
    lock.release()


def test_a_connection_dropped_after_commit_is_a_warning(caplog):
    connection = Connection()
    lock = HeldLock(connection, RELEASE, interval=60)
    connection.dropped = True
    with caplog.at_level("WARNING", logger="metatables.api.backend.backends.catalog"):
        lock.release()  # Committed work stays a success.
    assert "server released the lock with it" in caplog.text
