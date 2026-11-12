"""SQLite foreign-key enforcement never needs access to the referencing tables (#105).

A write depends only on the written table's own grants; what a foreign key does
belongs to the referencing table (ADR 0007). SQLite asks the authorizer about the
reads and writes it makes to enforce keys as it asks about the statement's own, so
the backend allows those only for a statement that names nothing outside the grants.
The caller here may read and write `parent`; the referencing tables belong to
another application.
"""

import sqlite3
from dataclasses import replace
from uuid import uuid4

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext
from sqlalchemy.orm import Session

from metatables.api.backend.backends.access import ExecutionIdentity
from metatables.api.backend.backends.contracts import OperationContext, SQLExecutionError
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.api.backend.persistence.database import create_catalog_engine

DELETE = "DELETE FROM parent WHERE uid = :uid"
PARENT = "CREATE TABLE parent (uid TEXT PRIMARY KEY)"
CASCADE = (
    "CREATE TABLE child (id INTEGER PRIMARY KEY, "
    "parent_uid TEXT REFERENCES parent (uid) ON DELETE CASCADE ON UPDATE CASCADE)",
    "CREATE TABLE grandchild (child_id INTEGER REFERENCES child (id) ON DELETE CASCADE)",
)


def identity(*tables):
    granted = frozenset(("main", table) for table in tables or ("parent",))
    return ExecutionIdentity(uuid4(), "fixture", None, granted, granted)


@pytest.fixture
def make_source(tmp_path):
    def make(*schema, rows=()):
        context = GitCodeRepositorySourceContext(
            tmp_path, "https://example.test/repo", "test", "refs/heads/test", "a" * 40
        )
        values = {"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path)}
        workspace = select_local_workspace(source=context, values=values)
        workspace.tables_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(workspace.tables_path) as raw:
            for statement in (PARENT, *schema):
                raw.execute(statement)
            raw.executemany("INSERT INTO parent VALUES (?)", [("p1",), ("p2",), ("p3",)])
            for statement in rows:
                raw.execute(statement)
        return workspace.data_source

    return make


def run(source, sql, *, statement_list=False, caller=None, operation="delete", **parameters):
    backend = backend_for(source)
    caller = caller or identity()
    if statement_list:
        return backend.sql.execute_transaction(
            identity=caller, operation=operation,
            statements=[dict(sql=sql, parameters=parameters)],
        )
    return backend.sql.execute(
        identity=caller, sql_text=sql, operation=operation,
        parameters=parameters, parameter_types=None,
    )


def rows(source, sql):
    with sqlite3.connect(source.connection.path) as raw:
        return raw.execute(sql).fetchall()


both = pytest.mark.parametrize("statement_list", [False, True], ids=["statement", "list"])


@both
def test_cascade_deletes_through_unreadable_tables(make_source, statement_list):
    source = make_source(*CASCADE, rows=(
        "INSERT INTO child VALUES (1, 'p1'), (3, 'p3')",
        "INSERT INTO grandchild VALUES (1), (3)",
    ))
    # Without referencing rows, and with rows two keys deep.
    assert run(source, DELETE, uid="p2", statement_list=statement_list)["row_count"] == 1
    assert run(source, DELETE, uid="p1", statement_list=statement_list)["row_count"] == 1
    assert rows(source, "SELECT uid FROM parent") == [("p3",)]
    assert rows(source, "SELECT id, parent_uid FROM child") == [(3, "p3")]
    assert rows(source, "SELECT child_id FROM grandchild") == [(3,)]


@both
def test_set_null_clears_the_unreadable_reference(make_source, statement_list):
    source = make_source(
        "CREATE TABLE child (id INTEGER PRIMARY KEY, "
        "parent_uid TEXT REFERENCES parent (uid) ON DELETE SET NULL)",
        rows=("INSERT INTO child VALUES (1, 'p1'), (3, 'p3')",),
    )
    assert run(source, DELETE, uid="p1", statement_list=statement_list)["row_count"] == 1
    assert rows(source, "SELECT id, parent_uid FROM child ORDER BY id") == [(1, None), (3, "p3")]


@both
@pytest.mark.parametrize("action", ["RESTRICT", "NO ACTION"])
def test_restrict_refuses_only_a_referenced_row(make_source, action, statement_list):
    source = make_source(
        f"CREATE TABLE child (parent_uid TEXT REFERENCES parent (uid) ON DELETE {action})",
        rows=("INSERT INTO child VALUES ('p1')",),
    )
    assert run(source, DELETE, uid="p2", statement_list=statement_list)["row_count"] == 1
    with pytest.raises(SQLExecutionError) as error:
        run(source, DELETE, uid="p1", statement_list=statement_list)
    assert error.value.code == "compiled_sql_database_error"
    assert "FOREIGN KEY constraint failed" in error.value.detail
    assert rows(source, "SELECT uid FROM parent ORDER BY uid") == [("p1",), ("p3",)]


@both
def test_key_update_cascades_into_the_unreadable_table(make_source, statement_list):
    source = make_source(*CASCADE, rows=("INSERT INTO child VALUES (1, 'p1')",))
    run(source, "UPDATE parent SET uid = 'p9' WHERE uid = 'p1'", operation="update",
        statement_list=statement_list)
    assert rows(source, "SELECT parent_uid FROM child") == [("p9",)]


def test_a_statement_list_deletes_several_parents_and_a_refusal_rolls_back(make_source):
    source = make_source(
        *CASCADE,
        "CREATE TABLE keeper (parent_uid TEXT REFERENCES parent (uid) ON DELETE RESTRICT)",
        rows=("INSERT INTO child VALUES (1, 'p1')", "INSERT INTO keeper VALUES ('p3')"),
    )
    backend = backend_for(source)
    statements = [dict(sql=DELETE, parameters={"uid": uid}) for uid in ("p1", "p2", "p3")]
    with pytest.raises(SQLExecutionError) as error:
        backend.sql.execute_transaction(identity=identity(), operation="delete", statements=statements)
    assert error.value.extra == {"statement_index": 2, "label": None}
    assert rows(source, "SELECT uid FROM parent ORDER BY uid") == [("p1",), ("p2",), ("p3",)]
    assert rows(source, "SELECT parent_uid FROM child") == [("p1",)]
    result = backend.sql.execute_transaction(
        identity=identity(), operation="delete", statements=statements[:2]
    )
    assert result["row_count"] == 1
    assert rows(source, "SELECT uid FROM parent") == [("p3",)]
    assert rows(source, "SELECT parent_uid FROM child") == []


def test_writing_a_table_needs_no_access_to_the_table_its_key_references(make_source):
    source = make_source(*CASCADE)
    child_only = identity("child")
    run(source, "INSERT INTO child VALUES (1, :uid)", uid="p1", caller=child_only, operation="insert")
    with pytest.raises(SQLExecutionError) as error:
        run(source, "INSERT INTO child VALUES (2, :uid)", uid="missing", caller=child_only,
            operation="insert")
    assert "FOREIGN KEY constraint failed" in error.value.detail
    assert rows(source, "SELECT id, parent_uid FROM child") == [(1, "p1")]


@both
@pytest.mark.parametrize(
    "sql",
    [
        # Each names the unreadable table itself, so it stays denied.
        "DELETE FROM parent WHERE uid IN (SELECT parent_uid FROM child) AND uid = :uid",
        "DELETE FROM parent WHERE uid = :uid AND EXISTS (SELECT 1 FROM grandchild)",
        "DELETE FROM parent WHERE uid = :uid RETURNING (SELECT count(*) FROM child)",
        "DELETE FROM child WHERE parent_uid = :uid",
        "UPDATE child SET parent_uid = NULL WHERE parent_uid = :uid",
        "INSERT INTO child (id, parent_uid) VALUES (9, :uid)",
        "WITH gone AS (SELECT id FROM child WHERE parent_uid = :uid) "
        "DELETE FROM parent WHERE uid IN (SELECT 'p1' FROM gone)",
    ],
)
def test_direct_access_to_a_referencing_table_stays_denied(make_source, sql, statement_list):
    source = make_source(*CASCADE, rows=(
        "INSERT INTO child VALUES (1, 'p1')", "INSERT INTO grandchild VALUES (1)",
    ))
    with pytest.raises(SQLExecutionError) as error:
        run(source, sql, uid="p1", statement_list=statement_list)
    assert "prohibited" in error.value.detail or "not authorized" in error.value.detail
    assert rows(source, "SELECT uid FROM parent ORDER BY uid") == [("p1",), ("p2",), ("p3",)]
    assert rows(source, "SELECT id, parent_uid FROM child") == [(1, "p1")]


def test_views_and_triggers_over_a_referencing_table_stay_denied(make_source):
    source = make_source(
        *CASCADE,
        "CREATE VIEW child_view AS SELECT parent_uid FROM child",
        "CREATE TABLE parent_log (uid TEXT)",
        "CREATE TRIGGER parent_watch AFTER DELETE ON parent WHEN old.uid = 'p2' BEGIN "
        "SELECT RAISE(ABORT, 'referenced') FROM child WHERE parent_uid = old.uid; END",
        rows=("INSERT INTO child VALUES (1, 'p1')",),
    )
    with pytest.raises(SQLExecutionError) as error:
        run(source, "DELETE FROM parent WHERE uid IN (SELECT parent_uid FROM child_view)",
            caller=identity("parent", "child_view"))
    assert "access to child.parent_uid is prohibited" in error.value.detail
    # The trigger fires on every delete from parent and reads `child` itself.
    with pytest.raises(SQLExecutionError) as error:
        run(source, DELETE, uid="p3")
    assert "access to child.parent_uid is prohibited" in error.value.detail
    assert rows(source, "SELECT uid FROM parent ORDER BY uid") == [("p1",), ("p2",), ("p3",)]


def test_the_allowance_ends_with_its_statement(make_source):
    source = make_source(*CASCADE, rows=("INSERT INTO child VALUES (1, 'p1')",))
    statements = [
        dict(sql=DELETE, parameters={"uid": "p2"}),
        dict(sql="SELECT parent_uid FROM child", parameters={}),
    ]
    with pytest.raises(SQLExecutionError) as error:
        backend_for(source).sql.execute_transaction(
            identity=identity(), operation="delete", statements=statements
        )
    assert error.value.extra == {"statement_index": 1, "label": None}
    assert "access to child.parent_uid is prohibited" in error.value.detail
    assert rows(source, "SELECT uid FROM parent ORDER BY uid") == [("p1",), ("p2",), ("p3",)]


def test_server_generated_writes_and_the_borrowed_request_transaction(make_source):
    """The adapters' restricted connection and the local API's borrowed transaction."""
    from metatables.api.backend.backends.adapters.sqlite_connection import open_sqlite_connection

    source = make_source(*CASCADE, rows=(
        "INSERT INTO child VALUES (1, 'p1'), (2, 'p2')", "INSERT INTO grandchild VALUES (1)",
    ))
    restricted = replace(source, execution_identity=identity())
    with open_sqlite_connection(restricted, access="write", operation="test") as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM parent WHERE uid = ?", ("p1",))
            with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
                cursor.execute("SELECT id FROM child")
    assert rows(source, "SELECT id FROM child") == [(2,)]
    assert rows(source, "SELECT child_id FROM grandchild") == []

    engine = create_catalog_engine(f"sqlite:///{source.connection.path}", allow_sqlite=True)
    try:
        with Session(engine) as session:
            session.connection()
            borrowed = replace(source, operation_context=OperationContext(
                source_uid=source.uid, owner="request", session=session))
            assert run(borrowed, DELETE, uid="p2")["row_count"] == 1
            session.commit()
    finally:
        engine.dispose()
    assert rows(source, "SELECT uid FROM parent") == [("p3",)]
    assert rows(source, "SELECT id FROM child") == []
