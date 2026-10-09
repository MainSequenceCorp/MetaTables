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
from metatables.api.request_timing import database_time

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
        max_rows=1000,
        offset=0,
        statement_timeout_ms=15000,
        raw_query=False,
    ):
        from metatables.transfer_contract import PageBudget, TransferError, remaining_seconds
        statement_timeout_ms = min(statement_timeout_ms, max(1, int(remaining_seconds() * 1000)))
        if (
            not 1 <= max_rows <= 10000
            or not 0 <= offset <= 1000000
            or not 1 <= statement_timeout_ms <= 60000
        ):
            raise SQLExecutionError(code="invalid_query_limits")
        if not sql_text.strip():
            raise SQLExecutionError(code="empty_sql")
        write = operation != "select"
        require_data_source_access(self.source, access='write' if write else 'read')
        if self.source.status != "AVAILABLE":
            raise PhysicalConnectionUnavailable()
        try:
            values = parameters_for(parameters, parameter_types, self.descriptor.dialect)
        except (ValueError, TypeError, KeyError, IndexError) as error:
            raise SQLExecutionError(code="invalid_sql_parameters") from error
        timed_out = False
        try:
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
                from metatables.transfer_contract import on_disconnect
                unregister_cancel = on_disconnect(cancel)
                # Running the statement and fetching its rows count as database time.
                fetchone = database_time(cursor.fetchone)
                complete = database_time(self.backend.access.complete)
                try:
                    database_time(self.backend.access.submit)(cursor, sql_text, values)
                    rows, full, budget = [], False, PageBudget()
                    if cursor.description:
                        names = [column[0] for column in cursor.description]
                        remaining = offset
                        while remaining:
                            if fetchone() is None:
                                break
                            remaining -= 1
                        while len(rows) < max_rows:
                            row = fetchone()
                            if row is None:
                                incomplete = False
                                break
                            row = json_value(dict(zip(names, row)))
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
                    else:
                        incomplete = False
                    if write:
                        # Finish effects even when their returned rows are truncated.
                        # Never cancel a successful mutation merely to shorten its response.
                        if cursor.description:
                            while fetchone() is not None:
                                remaining_seconds()
                        complete(cursor)
                        incomplete = False
                    elif not incomplete:
                        complete(cursor)
                    count = cursor.rowcount
                    if timed_out:
                        raise SQLExecutionError(code="sql_deadline_exceeded")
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
                code="sql_deadline_exceeded" if timed_out else "compiled_sql_database_error"
            ) from exc
        return dict(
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
