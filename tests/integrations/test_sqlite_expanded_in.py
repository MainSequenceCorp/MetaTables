"""IN lists and text UUIDs bind like equality on the local SQLite backend.

render_postcompile renames each IN value (uid_1 becomes uid_1_1, uid_1_2, ...); the
compiler must still run each value through its column type's bind processor
(MetaTables #100). A UUID written as text binds like a ``uuid.UUID``, as PostgreSQL
accepts it (MetaTables #101).
"""

import sqlite3
import uuid

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext
from sqlalchemy import Boolean, Column, Integer, MetaData, Table, Uuid, insert, select, tuple_

from metatables import MetaTableCompiledSQLOperation
from metatables.api.backend.backends.access import ExecutionIdentity
from metatables.api.backend.backends.registry import backend_for
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

item = Table(
    "item", MetaData(),
    Column("uid", Uuid(as_uuid=True), primary_key=True),
    Column("active", Boolean, nullable=False),
    Column("rank", Integer, nullable=False),
)
FIRST = uuid.UUID("95dcdfeb-f8c0-4b33-b942-4ecc3fc73431")
SECOND = uuid.UUID("0b8a3c1e-4f2d-4e6a-9c7b-1d2e3f405162")
MISSING = uuid.UUID("11111111-2222-4333-8444-555555555555")


@pytest.fixture
def run(tmp_path):
    context = GitCodeRepositorySourceContext(tmp_path, "https://example.test/repo", "test", "refs/heads/test", "a" * 40)
    workspace = select_local_workspace(source=context, values={"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path)})
    workspace.tables_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(workspace.tables_path) as raw:
        # How SQLAlchemy stores sa.Uuid and sa.Boolean on SQLite: 32-hex text and 0/1.
        raw.execute("CREATE TABLE item (uid CHAR(32) PRIMARY KEY, active BOOLEAN NOT NULL, rank INTEGER NOT NULL)")
    backend = backend_for(workspace.data_source)
    tables = frozenset({("main", "item")})
    identity = ExecutionIdentity(uuid.uuid4(), "fixture", None, tables, tables)

    def run(statement, operation="select"):
        compiled = compile_sqlalchemy_statement(
            statement, operation=operation, data_source_uid=str(workspace.data_source.uid), dialect="sqlite"
        )
        wire = MetaTableCompiledSQLOperation.model_validate_json(compiled.model_dump_json())  # What the API receives.
        return backend.sql.execute(
            identity=identity, sql_text=wire.statement.sql, operation=wire.operation,
            parameters=wire.statement.parameters, parameter_types=wire.statement.parameter_types,
        )["rows"]

    run(insert(item).values([dict(uid=FIRST, active=True, rank=1), dict(uid=SECOND, active=False, rank=2)]),
        operation="insert")
    return run


def ranks(rows):
    return sorted(row["rank"] for row in rows)


def test_uuid_in_finds_what_equality_finds(run):
    assert ranks(run(select(item.c.rank).where(item.c.uid == FIRST))) == [1]
    assert ranks(run(select(item.c.rank).where(item.c.uid.in_([FIRST])))) == [1]
    assert ranks(run(select(item.c.rank).where(item.c.uid.in_([FIRST, SECOND, MISSING])))) == [1, 2]
    assert ranks(run(select(item.c.rank).where(item.c.uid.not_in([FIRST])))) == [2]


def test_boolean_in_binds_as_stored(run):
    assert ranks(run(select(item.c.rank).where(item.c.active.in_([True])))) == [1]
    assert ranks(run(select(item.c.rank).where(item.c.active.in_([True, False])))) == [1, 2]


def test_tuple_in_binds_each_element_with_its_type(run):
    statement = select(item.c.rank).where(tuple_(item.c.uid, item.c.active).in_([(FIRST, True), (SECOND, True)]))
    assert ranks(run(statement)) == [1]


def test_in_binds_in_writes_too(run):
    run(item.update().where(item.c.uid.in_([SECOND])).values(rank=20), operation="update")
    run(item.delete().where(item.c.uid.in_([FIRST])), operation="delete")
    assert ranks(run(select(item.c.rank))) == [20]


@pytest.mark.parametrize("value", [str(FIRST), FIRST.hex, str(FIRST).upper(), FIRST])
def test_a_uuid_as_text_or_object_finds_the_row(run, value):
    assert ranks(run(select(item.c.rank).where(item.c.uid == value))) == [1]
    assert ranks(run(select(item.c.rank).where(item.c.uid.in_([value, str(SECOND)])))) == [1, 2]
    assert ranks(run(select(item.c.rank).where(item.c.uid.in_([value, MISSING])))) == [1]


def test_text_uuids_write_and_read_back_like_uuid_objects(run):
    added = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"
    run(insert(item).values(uid=added, active=True, rank=3), operation="insert")
    assert ranks(run(select(item.c.rank).where(item.c.uid == uuid.UUID(added)))) == [3]
    run(item.update().where(item.c.uid.in_([added])).values(rank=30), operation="update")
    assert ranks(run(select(item.c.rank).where(item.c.uid == added))) == [30]


@pytest.mark.parametrize("statement, name", [
    (select(item.c.rank).where(item.c.uid == "not-a-uuid"), "uid_1"),
    (select(item.c.rank).where(item.c.uid.in_([str(FIRST), "not-a-uuid"])), "uid_1_2"),
])
def test_text_that_is_not_a_uuid_fails_naming_its_parameter(run, statement, name):
    with pytest.raises(ValueError, match=f"Parameter '{name}' binds a Uuid column, but 'not-a-uuid' is not a UUID"):
        run(statement)
