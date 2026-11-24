"""Incremental collection shared by generated relation and time-index reads."""

from metatables.contracts.transfer import PageBudget, TransferLimitError


def collect_page(fetchmany, limit, *, latest=False):
    """Collect one page, asking the cursor for rows in batches.

    Each fetch is a database round trip, so a page costs a few fetches however
    many rows it holds (MetaTables #74). A batch asks for no more rows than the
    page can still use, plus the one that shows another page exists, and no more
    than the response budget holds at the largest row seen so far (before any
    row, the largest row allowed).
    """
    from .relation_tables import wire_value

    rows, budget, largest = [], PageBudget(), 0
    while True:
        room = budget.limits.max_response_bytes - budget.bytes
        wanted = max(1, min(limit + 1 - len(rows), room // (largest or budget.limits.max_row_bytes)))
        batch = fetchmany(wanted)
        for row in batch:
            if len(rows) == limit:
                if latest:
                    raise TransferLimitError("Latest observations exceed the row limit; narrow the coordinates.")
                return rows, True
            row = dict(row)
            used = budget.bytes
            if not budget.add(wire_value(row)):
                if latest:
                    raise TransferLimitError("Latest observations exceed the byte limit; narrow the coordinates.")
                return rows, True
            rows.append(row)
            largest = max(largest, budget.bytes - used)
        # A DB-API cursor returns fewer rows than asked only when none are left.
        if len(batch) < wanted:
            return rows, False


def sqlalchemy_page(connection, statement, limit, *, backend, latest=False):
    result = connection.execution_options(stream_results=True).execute(statement)
    cursor, complete = result.cursor, False
    try:
        mappings = result.mappings()
        rows, more = collect_page(mappings.fetchmany, limit, latest=latest)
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
