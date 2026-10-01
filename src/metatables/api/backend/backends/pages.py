"""Incremental collection shared by generated relation and time-index reads."""

from metatables.transfer_contract import PageBudget, TransferLimitError


def collect_page(fetchone, limit, *, latest=False):
    from .relation_tables import wire_value

    rows, budget = [], PageBudget()
    while (row := fetchone()) is not None:
        if len(rows) == limit:
            if latest:
                raise TransferLimitError("Latest observations exceed the row limit; narrow the coordinates.")
            return rows, True
        row = dict(row)
        if not budget.add(wire_value(row)):
            if latest:
                raise TransferLimitError("Latest observations exceed the byte limit; narrow the coordinates.")
            return rows, True
        rows.append(row)
    return rows, False


def sqlalchemy_page(connection, statement, limit, *, backend, latest=False):
    result = connection.execution_options(stream_results=True, yield_per=1,
                                           max_row_buffer=1).execute(statement)
    cursor, complete = result.cursor, False
    try:
        mappings = result.mappings()
        rows, more = collect_page(mappings.fetchone, limit, latest=latest)
        complete = not more
        return rows, more
    finally:
        if not complete and connection.dialect.name == "mysql":
            try:
                backend.access.cancel(connection.connection, cursor)
            finally:
                connection.invalidate()
                # Prevent PyMySQL SSCursor.close from draining the old result.
                cursor._result = None
        result.close()
