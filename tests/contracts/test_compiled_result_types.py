"""The compiler names a statement's Uuid result columns for the API (ADR 0027, MetaTables #103)."""

import pytest
from pydantic import ValidationError
from sqlalchemy import Column, MetaData, String, Table, Uuid, cast, insert, select, update
from sqlalchemy.types import TypeDecorator

from metatables import MetaTableCompiledSQLOperation
from metatables.api.app.routes.table_sql import CompiledOperation, CompiledTransaction
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement, compile_sqlalchemy_statements
from metatables.models.base import _payload_json

UID = "00000000-0000-0000-0000-000000000001"
item = Table(
    "item", MetaData(),
    Column("uid", Uuid(as_uuid=True), primary_key=True),
    Column("parent_uid", Uuid(as_uuid=False)),
    Column("name", String),
)


def compile(statement, dialect="sqlite", operation="select"):
    return compile_sqlalchemy_statement(statement, operation=operation, data_source_uid=UID, dialect=dialect)


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite", "mysql", "mssql"])
def test_uuid_result_columns_are_named_on_every_dialect(dialect):
    statement = compile(select(item.c.uid, item.c.parent_uid, item.c.name), dialect).statement
    assert statement.result_types == {"uid": "uuid", "parent_uid": "uuid"}
    returning = insert(item).values(uid=None, name="x").returning(item.c.uid.label("key"))
    assert compile(returning, dialect, "insert").statement.result_types == {"key": "uuid"}


class GUID(TypeDecorator):
    impl = Uuid
    cache_ok = True


wrapped = Table(
    "wrapped", MetaData(),
    Column("decorated", GUID),
    Column("uuid_on_sqlite", String().with_variant(Uuid(), "sqlite")),
    Column("text_on_postgresql", Uuid().with_variant(String(), "postgresql")),
)


@pytest.mark.parametrize(("dialect", "expected"), [
    ("sqlite", {"decorated", "uuid_on_sqlite", "text_on_postgresql"}),
    ("postgresql", {"decorated"}),
    ("mysql", {"decorated", "text_on_postgresql"}),
    ("mssql", {"decorated", "text_on_postgresql"}),
])
def test_the_type_the_dialect_runs_decides(dialect, expected):
    """A TypeDecorator over Uuid is a Uuid; a variant counts where it is one."""
    result_types = compile(select(wrapped), dialect).statement.result_types
    assert result_types == dict.fromkeys(expected, "uuid")


def test_only_uuid_typed_results_are_named():
    assert compile(select(cast(item.c.uid, String).label("text"))).statement.result_types is None
    assert compile(update(item).values(name="x"), operation="update").statement.result_types is None


def test_a_statement_without_uuid_results_keeps_its_wire_form():
    """APIs before 0.1.62 forbid unknown fields; only Uuid results add one."""
    assert "result_types" not in _payload_json(compile(select(item.c.name)))["statement"]
    assert _payload_json(compile(select(item.c.uid)))["statement"]["result_types"] == {"uid": "uuid"}


def test_each_statement_of_a_list_carries_its_own_result_types():
    transaction = compile_sqlalchemy_statements(
        [update(item).values(name="x"), insert(item).values(uid=None).returning(item.c.uid)],
        operation="insert", data_source_uid=UID, dialect="sqlite",
    )
    assert [statement.result_types for statement in transaction.statements] == [None, {"uid": "uuid"}]
    wire = CompiledTransaction.model_validate(_payload_json(transaction))
    assert wire.statements[1].result_types == {"uid": "uuid"}


def test_client_and_api_accept_only_known_result_types():
    payload = _payload_json(compile(select(item.c.uid)))
    assert CompiledOperation.model_validate(payload).statement.result_types == {"uid": "uuid"}
    payload["statement"]["result_types"] = {"uid": "uuid4"}
    with pytest.raises(ValidationError):
        CompiledOperation.model_validate(payload)
    with pytest.raises(ValidationError):
        MetaTableCompiledSQLOperation.model_validate(payload)
