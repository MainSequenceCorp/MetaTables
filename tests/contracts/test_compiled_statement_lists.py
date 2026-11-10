"""Client compilation of statement lists and of CTEs each dialect can run (ADR 0026)."""

import pytest
from pydantic import ValidationError
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    insert,
    literal,
    select,
    update,
)

from metatables import MetaTableCompiledSQLTransaction
from metatables.compiled_sql.v1 import (
    GuardedStatement,
    compile_sqlalchemy_statement,
    compile_sqlalchemy_statements,
)
from metatables.models import MAX_META_TABLE_TRANSACTION_STATEMENTS

UID = "00000000-0000-0000-0000-000000000001"
metadata = MetaData()
snapshot = Table("snapshot", metadata, Column("id", Integer, primary_key=True), Column("label", String))
row = Table("snapshot_row", metadata, Column("snapshot_id", Integer), Column("value", Integer))


def issue_98_statement():
    header = insert(snapshot).values(id=1, label="x").returning(snapshot.c.id).cte("header")
    removed = delete(row).where(row.c.snapshot_id == 1).returning(row.c.snapshot_id).cte("removed")
    return insert(row).from_select(["snapshot_id", "value"], select(header.c.id, literal(7))).add_cte(removed)


def test_only_postgresql_compiles_data_modifying_ctes():
    statement = issue_98_statement()
    compiled = compile_sqlalchemy_statement(statement, operation="insert", data_source_uid=UID, dialect="postgresql")
    assert compiled.statement.sql.startswith("WITH")
    for dialect, name in (("sqlite", "SQLite"), ("mysql", "MySQL"), ("mssql", "SQL Server")):
        with pytest.raises(ValueError, match=f"{name} runs only SELECT inside WITH") as error:
            compile_sqlalchemy_statement(statement, operation="insert", data_source_uid=UID, dialect=dialect)
        assert ("compile_sqlalchemy_statements" in str(error.value)) == (dialect == "sqlite")
    nested = select(select(insert(snapshot).values(id=2).returning(snapshot.c.id).cte("made").c.id).subquery())
    with pytest.raises(ValueError, match="'made' wraps an INSERT"):
        compile_sqlalchemy_statement(nested, operation="insert", data_source_uid=UID, dialect="sqlite")
    reading = select(snapshot.c.id).cte("ids")
    allowed = update(snapshot).where(snapshot.c.id.in_(select(reading.c.id))).values(label="y")
    assert compile_sqlalchemy_statement(allowed, operation="update", data_source_uid=UID, dialect="sqlite")


def test_statement_lists_compile_each_statement_with_its_guard():
    transaction = compile_sqlalchemy_statements(
        [
            GuardedStatement(select(snapshot.c.id).where(snapshot.c.id.in_([1, 2])), expect_rows=2, label="live"),
            delete(row).where(row.c.snapshot_id == 1),
            GuardedStatement(insert(row).values(snapshot_id=1, value=7).returning(row.c.value),
                             expect_rows="at_least_one"),
        ],
        operation="insert", data_source_uid=UID, dialect="sqlite", limits={"statement_timeout_ms": 30000},
    )
    assert isinstance(transaction, MetaTableCompiledSQLTransaction)
    assert transaction.dialect == "sqlite" and transaction.limits.statement_timeout_ms == 30000
    first, second, third = transaction.statements
    assert first.parameters == {"id_1_1": 1, "id_1_2": 2} and first.paramstyle == "named"
    assert (first.expect_rows, first.label) == (2, "live")
    assert (second.expect_rows, second.label) == (None, None)
    assert third.expect_rows == "at_least_one" and third.sql.endswith("RETURNING value")
    wire = transaction.model_dump(mode="json", exclude_none=True)
    assert "expect_rows" not in wire["statements"][1] and wire["statements"][0]["label"] == "live"


def test_statement_lists_refuse_reads_sizes_and_other_engines():
    statement = select(literal(1))
    offline = dict(data_source_uid=UID, dialect="sqlite")
    with pytest.raises(ValueError, match="is a write"):
        compile_sqlalchemy_statements([statement], operation="select", **offline)
    with pytest.raises(ValueError, match="1 to 32"):
        compile_sqlalchemy_statements([], operation="insert", **offline)
    with pytest.raises(ValueError, match="1 to 32"):
        compile_sqlalchemy_statements([statement] * 33, operation="insert", **offline)
    for dialect in ("mysql", "mssql"):
        with pytest.raises(ValueError, match="PostgreSQL and SQLite DataSources only"):
            compile_sqlalchemy_statements([statement], operation="insert", data_source_uid=UID, dialect=dialect)
    for bad in (True, -1, "2", "at_most_one"):
        with pytest.raises(ValidationError):
            compile_sqlalchemy_statements([GuardedStatement(statement, expect_rows=bad)], operation="insert",
                                          **offline)


def test_client_and_api_bound_statement_lists_alike():
    from metatables.api.backend.backends.restricted_sql import MAX_TRANSACTION_STATEMENTS

    assert MAX_META_TABLE_TRANSACTION_STATEMENTS == MAX_TRANSACTION_STATEMENTS == 32
