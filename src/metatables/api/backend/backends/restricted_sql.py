"""Execute caller SQL verbatim on an admitted database identity.

No parser, table scope, SQL rewriting or object inspection belongs here.
"""

import json
import logging
import math
from datetime import date, datetime
from decimal import Decimal
from threading import Timer
from uuid import UUID

from metatables.api.backend.backends.contracts import (
    PhysicalConnectionUnavailable,
    SQLExecutionError,
)
from metatables.api.backend.contracts.values import utc_timestamp
from metatables.api.backend.domain.data_source_rules import require_data_source_access
from metatables.api.request_timing import database_statement, database_time

logger = logging.getLogger(__name__)


def json_value(value):
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def typed_row(row, result_types):
    """Render the result columns the compiler typed, whatever the engine returns (ADR 0027).

    SQLite and MySQL return a ``Uuid`` as the 32 hex characters they store; a "uuid"
    column returns dashed, as PostgreSQL's does. Text that is not a UUID returns unchanged.
    """
    for name, token in result_types.items():
        value = row.get(name)
        if token == "uuid" and isinstance(value, str):
            try:
                row[name] = str(UUID(value))
            except ValueError:
                pass
    return row


def parameters_for(values, types, dialect):
    values = dict(values or {}) if isinstance(values, dict) or values is None else list(values)
    for key, token in (types or {}).items():
        position = key if isinstance(values, dict) else int(key)
        value = values[position]
        if value is None:
            continue
        if token in {"datetime", "timestamp with time zone", "timestamptz"}:
            value = utc_timestamp(value)
            if dialect in {"mysql", "mssql"}:
                value = value.replace(tzinfo=None)
        elif token == "date" and isinstance(value, str):
            value = date.fromisoformat(value)
        elif token in {"json", "jsonb"}:
            if dialect == "postgresql":
                from psycopg.types.json import Jsonb

                value = Jsonb(json.loads(value) if isinstance(value, str) else value)
            elif not isinstance(value, str):
                value = json.dumps(value)
        values[position] = value
    if dialect == "postgresql":
        from psycopg.types.json import Jsonb

        convert = lambda value: Jsonb(value) if isinstance(value, dict) else value
        values = (
            {key: convert(value) for key, value in values.items()}
            if isinstance(values, dict)
            else [convert(value) for value in values]
        )
    if dialect == "sqlite":
        from metatables.api.backend.backends.adapters.sqlite_connection import bind_value

        def sqlite_value(value):
            return bind_value(value)

        values = (
            {k: sqlite_value(v) for k, v in values.items()}
            if isinstance(values, dict)
            else [sqlite_value(v) for v in values]
        )
    return values


# One statement list is one bounded request; ms-markets' largest write needs five.
MAX_TRANSACTION_STATEMENTS = 32
# The result key that carries a write's written relations to the route (MetaTables #117);
# None when the engine cannot tell (#141).
WRITTEN_RELATIONS = "written_relations"


def _statement_reference(index, statement):
    label = statement.get("label")
    return f"Statement {index}" + (f" ({label})" if label else "")


def _guard(index, statement, count):
    """Fail the whole transaction when a statement misses its row expectation."""
    expected = statement.get("expect_rows")
    if expected is None:
        return
    if expected == "at_least_one":
        met, wanted = count >= 1, "at least one row"
    else:
        met, wanted = count == expected, f"exactly {expected} row{'' if expected == 1 else 's'}"
    if not met:
        raise SQLExecutionError(
            f"{_statement_reference(index, statement)} matched {count} row{'' if count == 1 else 's'}; "
            f"it expects {wanted}. The transaction was rolled back.",
            code="compiled_sql_guard_failed",
            extra=dict(statement_index=index, label=statement.get("label"),
                       expect_rows=expected, row_count=count),
        )


class RestrictedSQL:
    def __init__(self, backend):
        self.backend, self.source, self.descriptor = backend, backend.source, backend.descriptor

    def check_wire_contract(self, dialect, paramstyle):
        if (dialect, paramstyle) != (self.descriptor.dialect, self.descriptor.paramstyle):
            raise SQLExecutionError(code="compiled_sql_dialect_mismatch")

    def execute(
        self,
        *,
        identity,
        sql_text,
        operation="select",
        parameters=None,
        parameter_types=None,
        result_types=None,
        max_rows=1000,
        offset=0,
        statement_timeout_ms=15000,
        raw_query=False,
    ):
        statement = dict(sql=sql_text, parameters=parameters, parameter_types=parameter_types,
                         result_types=result_types)
        return self._run(identity, [statement], operation=operation, max_rows=max_rows,
                         offset=offset, statement_timeout_ms=statement_timeout_ms, transaction=False)

    def execute_transaction(
        self,
        *,
        identity,
        statements,
        operation,
        max_rows=1000,
        offset=0,
        statement_timeout_ms=15000,
    ):
        """Run caller statements in order in one API-owned write transaction (ADR 0026).

        Each statement goes to the driver on its own, as in ``execute``. After each one
        the driver must report the API's transaction still open; a row expectation that
        a statement misses fails the operation. Any failure rolls back every statement.
        The deadline and row limits cover the whole list; the last statement's rows return.
        """
        if operation == "select":
            raise SQLExecutionError(code="compiled_sql_statement_list_requires_write")
        if not self.backend.access.statement_lists:
            raise SQLExecutionError(code="compiled_sql_statement_list_unsupported")
        if not 1 <= len(statements) <= MAX_TRANSACTION_STATEMENTS:
            raise SQLExecutionError(code="compiled_sql_statement_list_size")
        return self._run(identity, list(statements), operation=operation, max_rows=max_rows,
                         offset=offset, statement_timeout_ms=statement_timeout_ms, transaction=True)

    def _run(self, identity, statements, *, operation, max_rows, offset, statement_timeout_ms, transaction):
        from metatables.contracts.transfer import PageBudget, TransferError, remaining_seconds
        statement_timeout_ms = min(statement_timeout_ms, max(1, int(remaining_seconds() * 1000)))
        if (
            not 1 <= max_rows <= 10000
            or not 0 <= offset <= 1000000
            or not 1 <= statement_timeout_ms <= 60000
        ):
            raise SQLExecutionError(code="invalid_query_limits")

        def where(index):
            # Only statement lists name the failing statement; single requests keep their body.
            if not transaction or index is None:
                return None
            return dict(statement_index=index, label=statements[index].get("label"))

        for index, statement in enumerate(statements):
            if not statement["sql"].strip():
                raise SQLExecutionError(code="empty_sql", extra=where(index))
        write = operation != "select"
        require_data_source_access(self.source, access='write' if write else 'read')
        if self.source.status != "AVAILABLE":
            raise PhysicalConnectionUnavailable()
        bound = []
        for index, statement in enumerate(statements):
            try:
                bound.append(parameters_for(
                    statement.get("parameters"), statement.get("parameter_types"), self.descriptor.dialect
                ))
            except (ValueError, TypeError, KeyError, IndexError) as error:
                raise SQLExecutionError(code="invalid_sql_parameters", extra=where(index)) from error
        timed_out = False
        current = None
        written = None
        last = len(statements) - 1
        try:
            # One connection, one transaction and one deadline for every statement.
            with self.backend.access.connection(
                identity, write=write, timeout=statement_timeout_ms
            ) as connection:
                cursor = self.backend.access.result_cursor(connection)
                incomplete = True

                def cancel():
                    nonlocal timed_out
                    timed_out = True
                    try:
                        self.backend.access.cancel(connection, cursor)
                    except Exception:
                        # Do not leak connection details from a timer thread.
                        logger.warning("SQL cancellation failed; closing the connection", exc_info=True)
                        connection.close()

                timer = Timer(remaining_seconds(statement_timeout_ms / 1000), cancel)
                timer.daemon = True
                timer.start()
                from metatables.contracts.transfer import on_disconnect
                unregister_cancel = on_disconnect(cancel)
                # Running the statement and fetching its rows count as database time.
                fetchone = database_time(cursor.fetchone)
                complete = database_time(self.backend.access.complete)
                submit = database_statement(self.backend.access.submit)
                try:
                    for current, (statement, values) in enumerate(zip(statements, bound)):
                        submit(cursor, statement["sql"], values)
                        seen = 0
                        if current < last:
                            # Earlier statements' rows are counted for guards, never returned.
                            if cursor.description:
                                while fetchone() is not None:
                                    seen += 1
                                    remaining_seconds()
                            complete(cursor)
                        else:
                            rows, full, budget = [], False, PageBudget()
                            if cursor.description:
                                names = [column[0] for column in cursor.description]
                                result_types = statement.get("result_types") or {}
                                remaining = offset
                                while remaining:
                                    if fetchone() is None:
                                        break
                                    seen += 1
                                    remaining -= 1
                                while len(rows) < max_rows:
                                    row = fetchone()
                                    if row is None:
                                        incomplete = False
                                        break
                                    seen += 1
                                    row = json_value(typed_row(dict(zip(names, row)), result_types))
                                    try:
                                        fits = budget.add(row)
                                    except TransferError:
                                        if not write:
                                            raise
                                        fits = False
                                    if not fits:
                                        full = True
                                        break
                                    rows.append(row)
                                full = full or len(rows) == max_rows
                                if incomplete and not write and self.backend.access.finished(cursor):
                                    # The page ended exactly with the result (MetaTables #123):
                                    # keep the connection, and the page still reports more.
                                    incomplete = False
                            else:
                                incomplete = False
                            if write:
                                # Finish effects even when their returned rows are truncated.
                                # Never cancel a successful mutation merely to shorten its response.
                                if cursor.description:
                                    while fetchone() is not None:
                                        seen += 1
                                        remaining_seconds()
                                complete(cursor)
                                incomplete = False
                            elif not incomplete:
                                complete(cursor)
                            count = cursor.rowcount
                        if timed_out:
                            raise SQLExecutionError(code="sql_deadline_exceeded", extra=where(current))
                        if transaction:
                            if not self.backend.access.transaction_intact(connection, cursor):
                                raise SQLExecutionError(
                                    f"{_statement_reference(current, statement)} ended or controlled "
                                    "the operation's transaction, which the API owns. The operation "
                                    "stopped and rolled back what was still open; that statement may "
                                    "already have committed the statements before it.",
                                    code="compiled_sql_transaction_ended",
                                    extra=where(current),
                                )
                            _guard(current, statement,
                                   seen if cursor.description else max(cursor.rowcount, 0))
                    # A failure from here on, such as the commit, belongs to no one statement.
                    current = None
                    if write:
                        # What the transaction wrote, reported by the engine before the
                        # commit, so the route can rebuild time-index statistics (#117).
                        written = self.backend.access.written_relations(connection)
                finally:
                    try:
                        self.backend.access.close_result(connection, cursor, incomplete=incomplete)
                    finally:
                        unregister_cancel()
                        timer.cancel()
                        timer.join()
        except (SQLExecutionError, TransferError):
            raise
        except Exception as exc:
            raise SQLExecutionError(
                "" if timed_out else str(getattr(exc, "orig", exc)),
                code="sql_deadline_exceeded" if timed_out else "compiled_sql_database_error",
                extra=where(current),
            ) from exc
        result = dict(
            ok=True,
            operation=operation,
            dialect=self.descriptor.dialect,
            row_count=len(rows) if operation == "select" else max(count, 0),
            rows=rows,
            truncated=full,
            max_rows=max_rows,
            pagination=dict(
                limit=max_rows,
                offset=offset,
                returned_count=len(rows),
                has_more=full,
                next_offset=offset + len(rows) if full else None,
            ),
        )
        if write:
            # For the route only, never the response: (schema, table) the write changed,
            # or None when the engine cannot tell (MetaTables #141).
            result[WRITTEN_RELATIONS] = written
        return result
