"""Statement lists on a SQLite source that opens its own connection (ADR 0026).

The local API borrows the request transaction instead; `tests/e2e/test_statement_lists.py`
covers that path through HTTP.
"""

import sqlite3
import time
from uuid import uuid4

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext

from metatables.api.backend.backends.access import ExecutionIdentity
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.backends.restricted_sql import MAX_TRANSACTION_STATEMENTS
from metatables.api.backend.backends.sqlite_access import SQLiteAccess
from metatables.api.backend.integrations.local_workspace import select_local_workspace

SCHEMA = (
    "CREATE TABLE portfolio (id INTEGER PRIMARY KEY, retired INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, label TEXT NOT NULL)",
    "CREATE TABLE holding (snapshot_id INTEGER NOT NULL REFERENCES snapshot(id), "
    "symbol TEXT NOT NULL, quantity INTEGER NOT NULL, PRIMARY KEY (snapshot_id, symbol))",
    "CREATE TABLE filler (n INTEGER NOT NULL)",
)
LIVE = "SELECT id FROM portfolio WHERE id IN (:a, :b) AND retired = 0"
UPSERT = ("INSERT INTO snapshot (id, label) VALUES (1, :label) "
          "ON CONFLICT (id) DO UPDATE SET label = excluded.label")
CLEAR = "DELETE FROM holding WHERE snapshot_id = 1"
INSERT = ("INSERT INTO holding (snapshot_id, symbol, quantity) VALUES (1, :s1, :q1), (1, :s2, :q2) "
          "RETURNING symbol, quantity")


@pytest.fixture
def source(tmp_path):
    context = GitCodeRepositorySourceContext(
        tmp_path, "https://example.test/repo", "test", "refs/heads/test", "a" * 40
    )
    workspace = select_local_workspace(source=context, values={"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path)})
    workspace.tables_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(workspace.tables_path) as raw:
        for statement in SCHEMA:
            raw.execute(statement)
        raw.executemany("INSERT INTO portfolio (id) VALUES (?)", [(1,), (2,)])
        raw.execute("INSERT INTO snapshot VALUES (1, 'old')")
        raw.execute("INSERT INTO holding VALUES (1, 'OLD', 5)")
        raw.executemany("INSERT INTO filler VALUES (?)", [(n,) for n in range(3000)])
    assert workspace.data_source.operation_context is None, "This file covers the source's own connection"
    return workspace.data_source


def run(source, statements, **limits):
    tables = frozenset(("main", name) for name in ("portfolio", "snapshot", "holding", "filler"))
    identity = ExecutionIdentity(uuid4(), "fixture", None, tables, tables)
    return backend_for(source).sql.execute_transaction(
        identity=identity, statements=statements, operation="upsert", **limits
    )


def state(source):
    with sqlite3.connect(source.connection.path) as raw:
        return (raw.execute("SELECT label FROM snapshot").fetchall(),
                raw.execute("SELECT symbol, quantity FROM holding ORDER BY symbol").fetchall())


def snapshot_write(label="new", rows=(("A", 1), ("B", 2)), guard=2):
    (s1, q1), (s2, q2) = rows
    return [
        dict(sql=LIVE, parameters={"a": 1, "b": 2}, expect_rows=guard, label="live_portfolios"),
        dict(sql=UPSERT, parameters={"label": label}),
        dict(sql=CLEAR, parameters={}),
        dict(sql=INSERT, parameters={"s1": s1, "q1": q1, "s2": s2, "q2": q2}),
    ]


def test_the_last_statements_rows_return_and_every_write_commits(source):
    result = run(source, snapshot_write())
    assert sorted((row["symbol"], row["quantity"]) for row in result["rows"]) == [("A", 1), ("B", 2)]
    assert result["ok"] and result["operation"] == "upsert" and result["dialect"] == "sqlite"
    assert result["truncated"] is False and result["pagination"]["returned_count"] == 2
    assert state(source) == ([("new",)], [("A", 1), ("B", 2)])


def test_a_failing_later_statement_rolls_back_every_earlier_write(source):
    with pytest.raises(SQLExecutionError) as error:
        run(source, snapshot_write(rows=(("A", 1), ("A", 2))))  # Duplicate primary key.
    assert error.value.code == "compiled_sql_database_error"
    assert "UNIQUE" in error.value.detail
    assert error.value.extra == {"statement_index": 3, "label": None}
    assert state(source) == ([("old",)], [("OLD", 5)])


def test_a_missed_guard_rolls_back_and_names_its_statement(source):
    with sqlite3.connect(source.connection.path) as raw:
        raw.execute("UPDATE portfolio SET retired = 1 WHERE id = 2")
    with pytest.raises(SQLExecutionError) as error:
        run(source, snapshot_write())
    assert error.value.code == "compiled_sql_guard_failed"
    assert error.value.extra == dict(statement_index=0, label="live_portfolios", expect_rows=2, row_count=1)
    assert state(source) == ([("old",)], [("OLD", 5)])


def test_a_guard_after_writes_counts_changed_rows_and_rolls_them_back(source):
    statements = snapshot_write()[:3] + [
        dict(sql="DELETE FROM holding WHERE symbol = 'MISSING'", expect_rows="at_least_one", label="must_delete"),
        snapshot_write()[3],
    ]
    with pytest.raises(SQLExecutionError) as error:
        run(source, statements)
    assert error.value.extra == dict(statement_index=3, label="must_delete", expect_rows="at_least_one", row_count=0)
    assert state(source) == ([("old",)], [("OLD", 5)])
    # The same count passes: one row changed by an UPDATE without RETURNING.
    statements[3] = dict(sql="UPDATE portfolio SET retired = 0 WHERE id = 1", expect_rows=1)
    assert len(run(source, statements)["rows"]) == 2


def test_transaction_control_is_refused_by_the_authorizer_and_rolls_back(source):
    statements = snapshot_write()
    statements.insert(2, dict(sql="COMMIT", parameters={}))
    with pytest.raises(SQLExecutionError) as error:
        run(source, statements)
    assert error.value.code == "compiled_sql_database_error" and "not authorized" in error.value.detail
    assert error.value.extra["statement_index"] == 2
    assert state(source) == ([("old",)], [("OLD", 5)])


def test_a_transaction_the_driver_reports_ended_stops_the_list(source, monkeypatch):
    """Caller SQL cannot end it on SQLite; this stands in for one that did."""
    original = SQLiteAccess.submit

    def submit(self, cursor, statement, parameters):
        if statement == "SELECT 'ends the transaction'":
            # Past the authorizer, which would refuse COMMIT itself.
            cursor.connection.set_authorizer(None)
            cursor.connection.commit()
        return original(self, cursor, statement, parameters)

    monkeypatch.setattr(SQLiteAccess, "submit", submit)
    statements = snapshot_write()
    statements.insert(2, dict(sql="SELECT 'ends the transaction'", label="ender"))
    with pytest.raises(SQLExecutionError) as error:
        run(source, statements)
    assert error.value.code == "compiled_sql_transaction_ended"
    assert error.value.extra == {"statement_index": 2, "label": "ender"}
    # What ran before the commit stays committed; nothing after it ran.
    assert state(source) == ([("new",)], [("OLD", 5)])


def test_statement_lists_are_writes_bounded_in_size_and_engine(source, monkeypatch):
    statement = dict(sql="SELECT 1")
    tables = frozenset()
    identity = ExecutionIdentity(uuid4(), "fixture", None, tables, tables)
    sql = backend_for(source).sql
    cases = (
        ("select", [statement], "compiled_sql_statement_list_requires_write"),
        ("insert", [], "compiled_sql_statement_list_size"),
        ("insert", [statement] * (MAX_TRANSACTION_STATEMENTS + 1), "compiled_sql_statement_list_size"),
    )
    for operation, statements, code in cases:
        with pytest.raises(SQLExecutionError) as error:
            sql.execute_transaction(identity=identity, statements=statements, operation=operation)
        assert error.value.code == code
    with pytest.raises(SQLExecutionError) as error:
        sql.execute_transaction(identity=identity, statements=[dict(sql=" ")], operation="insert")
    assert error.value.code == "empty_sql" and error.value.extra["statement_index"] == 0
    monkeypatch.setattr(SQLiteAccess, "statement_lists", False)
    with pytest.raises(SQLExecutionError) as error:
        sql.execute_transaction(identity=identity, statements=[statement], operation="insert")
    assert error.value.code == "compiled_sql_statement_list_unsupported"


def test_one_deadline_covers_the_whole_list(source):
    slow = dict(sql="SELECT count(*) AS n FROM filler a, filler b WHERE a.n + b.n > 0")
    started = time.monotonic()
    run(source, [slow])
    single = time.monotonic() - started
    if single < 0.1:
        pytest.skip("This machine runs the slow statement too fast to time")
    budget_ms = int(single * 1000 * 1.6)
    started = time.monotonic()
    with pytest.raises(SQLExecutionError) as error:
        run(source, [snapshot_write()[1], slow, slow, slow], statement_timeout_ms=budget_ms)
    elapsed = time.monotonic() - started
    # Per-statement timeouts would let all three run; one deadline stops the second or third.
    assert elapsed < single * 2.5, (elapsed, single)
    assert error.value.code in {"sql_deadline_exceeded", "compiled_sql_database_error"}
    assert error.value.extra["statement_index"] in {1, 2, 3}
    assert state(source) == ([("old",)], [("OLD", 5)])


def test_a_write_reports_every_table_it_may_change_and_a_read_reports_none(source):
    """The authorizer names each statement's targets and what its foreign keys change (#117)."""
    with sqlite3.connect(source.connection.path) as raw:
        raw.execute("CREATE TABLE note (snapshot_id INTEGER NOT NULL REFERENCES snapshot(id) "
                    "ON DELETE CASCADE, body TEXT NOT NULL)")
        raw.execute("INSERT INTO note VALUES (1, 'about the old snapshot')")
    result = run(source, [
        dict(sql=LIVE, parameters={"a": 1, "b": 2}, expect_rows=2),
        dict(sql=CLEAR, parameters={}),
        dict(sql="DELETE FROM snapshot WHERE id = 1", parameters={}),
    ])
    # The guard only read portfolio; the delete's foreign key changed note, which the
    # caller holds no grant on.
    assert result["written_relations"] == {(None, "holding"), (None, "snapshot"), (None, "note")}
    with sqlite3.connect(source.connection.path) as raw:
        assert raw.execute("SELECT count(*) FROM note").fetchone() == (0,)
    tables = frozenset(("main", name) for name in ("portfolio", "snapshot", "holding", "filler"))
    read = backend_for(source).sql.execute(
        identity=ExecutionIdentity(uuid4(), "fixture", None, tables, tables),
        sql_text="SELECT id FROM portfolio",
    )
    assert "written_relations" not in read


def compiled(source, statements):
    """``statements`` as the client compiles them for this SQLite source, ready to run."""
    from metatables.compiled_sql.v1 import compile_sqlalchemy_statements

    transaction = compile_sqlalchemy_statements(statements, operation="upsert", dialect="sqlite",
                                                data_source_uid=str(source.uid))
    for statement in transaction.statements:
        assert statement.paramstyle == "qmark" and isinstance(statement.parameters, list)
        assert statement.sql.count("?") == len(statement.parameters)
    return [statement.model_dump(include={"sql", "parameters", "parameter_types", "expect_rows", "label"})
            for statement in transaction.statements]


def test_a_statement_near_sqlites_parameter_limit_prepares_in_linear_time(source):
    """#121: named parameters made preparing this list take seconds of CPU, past its deadline."""
    from sqlalchemy import Column, Integer, MetaData, String, Table, delete, insert

    holding = Table("holding", MetaData(), Column("snapshot_id", Integer), Column("symbol", String),
                    Column("quantity", Integer))
    rows = [{"snapshot_id": 1, "symbol": f"S{n:05d}", "quantity": n} for n in range(10_900)]
    statements = compiled(source, [delete(holding).where(holding.c.snapshot_id == 1),
                                   insert(holding).values(rows)])
    assert len(statements[1]["parameters"]) == 32_700  # SQLite allows 32,766 per statement.
    started = time.process_time()
    run(source, statements)
    # The same list with named parameters took about 7 s of CPU on the machine in #121; by
    # position it takes a fraction of a second. CPU time does not grow with machine load.
    assert time.process_time() - started < 3, "Preparing the statement is no longer linear"
    with sqlite3.connect(source.connection.path) as raw:
        assert raw.execute("SELECT count(*), sum(quantity) FROM holding").fetchone() == (
            10_900, sum(range(10_900)))


def test_a_repeated_parameter_and_an_expanding_list_bind_by_position(source):
    from sqlalchemy import Column, Integer, MetaData, String, Table, bindparam, select, update

    portfolio = Table("portfolio", MetaData(), Column("id", Integer, primary_key=True), Column("retired", Integer))
    snapshot = Table("snapshot", MetaData(), Column("id", Integer, primary_key=True), Column("label", String))
    label = bindparam("label", "twice")
    statements = compiled(source, [
        update(snapshot).where(snapshot.c.id == 1).values(label=label + "-" + label),
        select(portfolio.c.id).where(portfolio.c.id.in_([1, 2, 3])).order_by(portfolio.c.id),
    ])
    assert statements[0]["parameters"].count("twice") == 2
    assert statements[1]["parameters"] == [1, 2, 3]
    assert [row["id"] for row in run(source, statements)["rows"]] == [1, 2]
    assert state(source)[0] == [("twice-twice",)]
