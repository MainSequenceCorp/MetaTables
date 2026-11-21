"""Psycopg single-row protocol, including commands without a row result.

Psycopg's public stream() rejects COMMAND_OK and omits its affected count.
This small cursor specialization retains those terminal results so the same
extended protocol supports the existing verbatim SQL command contract.
"""

import psycopg
from psycopg.generators import fetch
from psycopg.pq import ExecStatus


class CommandStreamCursor(psycopg.Cursor):
    def _stream_fetchone_gen(self, first):
        result = yield from fetch(self._pgconn)
        if result is None:
            return None
        if result.status == ExecStatus.SINGLE_TUPLE:
            self.pgresult = result
            self._tx.set_pgresult(result, set_loaders=first)
            if first:
                self._make_row = self._make_row_maker()
            return result
        if result.status in (ExecStatus.TUPLES_OK, ExecStatus.COMMAND_OK):
            self.pgresult = result
            self._rowcount = result.command_tuples if result.command_tuples is not None else -1
            # Consume protocol completion, not data rows. Extended protocol
            # rejects multiple statements, as the previous prepare=True did.
            while (extra := (yield from fetch(self._pgconn))) is not None:
                self._raise_for_result(extra)
            return None
        return self._raise_for_result(result)


class StreamingCursor:
    def __init__(self, connection):
        if psycopg.__version__ != "3.3.6":
            from .contracts import SQLExecutionError
            raise SQLExecutionError(code="sql_streaming_driver_version_unsupported")
        self.cursor = CommandStreamCursor(connection)
        self.iterator = None
        self.first = None

    def execute(self, statement, parameters=None, **_):
        self.iterator = self.cursor.stream(statement, parameters, size=1)
        self.first = next(self.iterator, None)

    @property
    def description(self):
        return self.cursor.description

    @property
    def rowcount(self):
        return self.cursor.rowcount

    @property
    def statusmessage(self):
        """The server's command tag for the last finished statement, such as ``INSERT 0 3``."""
        return self.cursor.statusmessage

    def fetchone(self):
        if self.first is not None:
            row, self.first = self.first, None
            return row
        return next(self.iterator, None)

    def finished(self):
        """Whether the result already ended, known without waiting on the server.

        True only when libpq already holds both the terminal result and protocol
        completion; they are consumed so the connection can be reused. An unread row
        or anything still on its way answers False, leaving the read to cancellation.
        """
        if self.first is not None:
            return False
        pgconn = self.cursor._pgconn
        try:
            pgconn.consume_input()
            ending = self.cursor._stream_fetchone_gen(False)
            # The generator yields only when it would wait for the server.
            next(ending)
        except StopIteration as stop:
            return stop.value is None
        except Exception:
            return False
        ending.close()
        return False

    def close(self):
        if self.iterator is not None:
            self.iterator.close()
        self.cursor.close()
