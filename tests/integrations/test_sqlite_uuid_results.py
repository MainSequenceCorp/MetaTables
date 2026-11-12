"""Uuid result columns return dashed on the local SQLite backend, as on PostgreSQL.

SQLite stores ``sa.Uuid`` as 32 hex characters and returns that text. The compiler
names the statement's ``Uuid`` result columns in ``result_types`` and the API renders
them dashed (ADR 0027, MetaTables #103). Only declared types decide, never the text.
"""

import sqlite3
import uuid

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext
from sqlalchemy import (
    Column,
    MetaData,
    String,
    Table,
    Uuid,
    cast,
    delete,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.types import TypeDecorator

from metatables import MetaTableCompiledSQLOperation, MetaTableCompiledSQLTransaction
from metatables.api.backend.backends.access import ExecutionIdentity
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement, compile_sqlalchemy_statements

metadata = MetaData()
item = Table(
    "item", metadata,
    Column("uid", Uuid(as_uuid=True), primary_key=True),
    Column("parent_uid", Uuid(as_uuid=False)),
    Column("name", String),
)
child = Table(
    "child", metadata,
    Column("uid", Uuid(), primary_key=True),
    Column("item_uid", Uuid()),
)
KEY = uuid.UUID("95dcdfeb-f8c0-4b33-b942-4ecc3fc73431")
PARENT = uuid.UUID("0f3c2b7e-5d41-4c1a-9e57-3a1f0d6b8c22")
CHILD = uuid.UUID("0b8a3c1e-4f2d-4e6a-9c7b-1d2e3f405162")


@pytest.fixture
def backend(tmp_path):
    context = GitCodeRepositorySourceContext(tmp_path, "https://example.test/repo", "test", "refs/heads/test", "a" * 40)
    workspace = select_local_workspace(source=context, values={"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path)})
    workspace.tables_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(workspace.tables_path) as raw:
        # How SQLAlchemy's DDL creates sa.Uuid on SQLite.
        raw.execute("CREATE TABLE item (uid CHAR(32) PRIMARY KEY, parent_uid CHAR(32), name VARCHAR)")
        raw.execute("CREATE TABLE child (uid CHAR(32) PRIMARY KEY, item_uid CHAR(32))")
    backend = backend_for(workspace.data_source)
    tables = frozenset({("main", "item"), ("main", "child")})
    backend.identity = ExecutionIdentity(uuid.uuid4(), "fixture", None, tables, tables)
    backend.data_source_uid = str(workspace.data_source.uid)
    return backend


@pytest.fixture
def run(backend):
    def run(statement, operation="select"):
        compiled = compile_sqlalchemy_statement(
            statement, operation=operation, data_source_uid=backend.data_source_uid, dialect="sqlite"
        )
        wire = MetaTableCompiledSQLOperation.model_validate_json(compiled.model_dump_json())  # What the API receives.
        return backend.sql.execute(
            identity=backend.identity, sql_text=wire.statement.sql, operation=wire.operation,
            parameters=wire.statement.parameters, parameter_types=wire.statement.parameter_types,
            result_types=wire.statement.result_types,
        )["rows"]

    return run


@pytest.fixture
def stored(run):
    run(insert(item).values(uid=KEY, parent_uid=str(PARENT), name="first"), operation="insert")
    run(insert(child).values(uid=CHILD, item_uid=KEY), operation="insert")
    return run


def test_returning_gives_dashed_uuids(run):
    rows = run(insert(item).values(uid=KEY, parent_uid=str(PARENT), name="first")
               .returning(item.c.uid, item.c.parent_uid, item.c.name), operation="insert")
    assert rows == [{"uid": str(KEY), "parent_uid": str(PARENT), "name": "first"}]
    assert run(update(item).values(name="renamed").returning(item.c.uid), operation="update") == [{"uid": str(KEY)}]
    assert run(delete(item).returning(item.c.uid.label("gone")), operation="delete") == [{"gone": str(KEY)}]


def test_select_gives_dashed_uuids_under_their_result_names(stored):
    assert stored(select(item)) == [{"uid": str(KEY), "parent_uid": str(PARENT), "name": "first"}]
    assert stored(select(item.c.uid.label("key"))) == [{"key": str(KEY)}]
    # A second uid returns as uid_1; both are typed.
    joined = select(item.c.uid, child.c.uid).join_from(item, child, item.c.uid == child.c.item_uid)
    assert stored(joined) == [{"uid": str(KEY), "uid_1": str(CHILD)}]
    assert stored(select(func.max(child.c.item_uid))) == [{"max_1": str(KEY)}]
    assert stored(text("SELECT uid FROM item").columns(uid=Uuid())) == [{"uid": str(KEY)}]


class GUID(TypeDecorator):
    impl = Uuid
    cache_ok = True


def test_a_decorated_or_sqlite_variant_uuid_returns_dashed(stored):
    # The same stored columns, declared through a TypeDecorator and a SQLite-only variant.
    wrapped = Table(
        "item", MetaData(),
        Column("uid", GUID, primary_key=True),
        Column("parent_uid", String().with_variant(Uuid(), "sqlite")),
    )
    assert stored(select(wrapped)) == [{"uid": str(KEY), "parent_uid": str(PARENT)}]


def test_only_declared_types_decide(stored):
    # A cast to text is text: the stored hex returns as it is.
    assert stored(select(cast(item.c.uid, String).label("uid_text"))) == [{"uid_text": KEY.hex}]
    assert stored(text("SELECT uid FROM item")) == [{"uid": KEY.hex}]
    assert stored(select(item.c.uid).where(item.c.uid == uuid.uuid4())) == []


def test_null_and_text_that_is_not_a_uuid_return_unchanged(run, backend):
    run(insert(item).values(uid=KEY, parent_uid=None, name="first"), operation="insert")
    with sqlite3.connect(backend.source.connection.path) as raw:
        raw.execute("INSERT INTO child (uid, item_uid) VALUES ('not-a-uuid', NULL)")
    assert run(select(item.c.parent_uid)) == [{"parent_uid": None}]
    assert run(select(child.c.uid)) == [{"uid": "not-a-uuid"}]


def test_statement_list_returns_the_last_statements_uuids_dashed(stored, backend):
    other = uuid.uuid4()
    transaction = compile_sqlalchemy_statements(
        [
            update(item).values(name="renamed").where(item.c.uid == KEY),
            insert(child).values(uid=other, item_uid=KEY).returning(child.c.uid, child.c.item_uid),
        ],
        operation="insert", data_source_uid=backend.data_source_uid, dialect="sqlite",
    )
    wire = MetaTableCompiledSQLTransaction.model_validate_json(transaction.model_dump_json())
    result = backend.sql.execute_transaction(
        identity=backend.identity, operation=wire.operation,
        statements=[statement.model_dump(include={"sql", "parameters", "parameter_types", "result_types"})
                    for statement in wire.statements],
    )
    assert result["rows"] == [{"uid": str(other), "item_uid": str(KEY)}]
