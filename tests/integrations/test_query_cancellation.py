"""A cancel never uses a statement or a connection that another thread has closed (#215)."""

from threading import Event, Thread

import pytest
import sqlalchemy as sa

from metatables.api.backend.backends import hosted
from metatables.api.backend.backends.hosted_access import MSSQLAccess
from metatables.api.backend.backends.mssql_cursor import (
    CancellableCursor,
    with_cancellable_cursors,
)
from metatables.contracts.transfer import OperationCancellation


class DriverCursor:
    """What matters of pyodbc's cursor: a cancel takes time and needs the open statement."""

    rowcount = 3

    def __init__(self):
        self.calls, self.cancelling, self.finish = [], Event(), Event()

    def cancel(self):
        self.calls.append("cancel")
        self.cancelling.set()
        assert self.finish.wait(5)
        self.calls.append("cancelled")

    def close(self):
        self.calls.append("close")


def started(target):
    thread = Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_a_close_waits_for_the_cancel_that_is_running():
    driver = DriverCursor()
    cursor = CancellableCursor(driver)
    cancel = started(cursor.cancel)
    assert driver.cancelling.wait(5)
    close = started(cursor.close)
    close.join(0.05)
    assert close.is_alive() and driver.calls == ["cancel"]
    driver.finish.set()
    cancel.join(5)
    close.join(5)
    assert driver.calls == ["cancel", "cancelled", "close"]


def test_a_cancel_after_the_close_does_nothing():
    driver = DriverCursor()
    cursor = CancellableCursor(driver)
    cursor.close()
    cursor.cancel()
    assert driver.calls == ["close"]


def test_everything_else_is_the_drivers_cursor():
    driver = DriverCursor()
    cursor = CancellableCursor(driver)
    cursor.fast_executemany = True
    assert driver.fast_executemany is True and cursor.rowcount == 3
    with pytest.raises(AttributeError):
        cursor.missing


def test_sqlalchemy_runs_every_statement_on_a_cancellable_cursor():
    engine = with_cancellable_cursors(sa.create_engine("sqlite://"))
    table = sa.Table("reading", sa.MetaData(), sa.Column("value", sa.Integer))
    table.create(engine)
    used = []
    sa.event.listen(engine, "before_cursor_execute",
                    lambda connection, cursor, *statement: used.append(cursor))
    with engine.begin() as connection:
        connection.execute(sa.insert(table), [{"value": 1}, {"value": 2}])
        assert connection.scalars(sa.select(table.c.value)).all() == [1, 2]
        with pytest.raises(sa.exc.OperationalError):
            connection.exec_driver_sql("SELECT missing")
    assert [(type(cursor), cursor._closed) for cursor in used] == [(CancellableCursor, True)] * 3


def test_sql_server_uses_cancellable_cursors_for_its_engines_and_for_caller_sql(monkeypatch):
    monkeypatch.setattr(hosted.sa, "create_engine", lambda url, _create=sa.create_engine, **options: _create("sqlite://"))
    engine = hosted.MSSQLCatalog.create_engine(object(), "mssql+pyodbc://")
    assert engine.dialect.execution_ctx_cls.__name__ == "CancellableContext"
    with engine.connect() as connection:
        assert type(MSSQLAccess.result_cursor(object(), connection.connection)) is CancellableCursor


def test_no_disconnect_callback_runs_once_its_operation_stopped_listening():
    scope, calls, running, finish = OperationCancellation(), [], Event(), Event()

    def cancel():
        running.set()
        assert finish.wait(5)
        calls.append("cancelled")

    unregister = scope.register(cancel)
    other = scope.register(lambda: calls.append("other"))
    disconnect = started(scope.cancel)
    assert running.wait(5)
    other()  # It stopped listening after the disconnect, and before its turn.
    stop = started(unregister)
    stop.join(0.05)
    assert stop.is_alive()
    finish.set()
    stop.join(5)
    disconnect.join(5)
    assert calls == ["cancelled"]


def test_an_operation_that_starts_after_the_disconnect_is_cancelled_at_once():
    scope, calls = OperationCancellation(), []
    scope.cancel()
    unregister = scope.register(lambda: calls.append("cancelled"))
    assert calls == ["cancelled"]
    unregister()
