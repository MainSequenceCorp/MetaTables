"""Atomic statement lists through the real client and API (ADR 0026, MetaTables #98).

An application migrates three tables and writes a snapshot as one transaction: a
guard on live portfolios, a header upsert, a delete and an insert that returns rows.
On the local runtime the API borrows the request's SQLite transaction. The PostgreSQL
case runs only with the disposable cluster of `scripts/test_postgresql.py`.
"""

from __future__ import annotations

import importlib
import sys

import pytest
from mainsequence.client.exceptions import BadRequestError
from sqlalchemy import MetaData, delete, insert, select, text, update

from metatables import MetaTable, MetaTableTransactionGuardError
from metatables.compiled_sql.v1 import (
    GuardedStatement,
    compile_sqlalchemy_statement,
    compile_sqlalchemy_statements,
    dialect_upsert,
)
from metatables.migrations.scaffold import scaffold_migration_package
from tests.e2e.test_application_owned_migrations import author, forget
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "snap_app"
MODELS = '''
from sqlalchemy import ForeignKey, Integer, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from metatables import PlatformManagedMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Portfolio(PlatformManagedMetaTable, Base):
    __tablename__ = "snap_app_portfolio"
    __metatable_identifier__ = "snap_app.portfolio"
    __metatable_namespace__ = "snap_app"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    retired: Mapped[int] = mapped_column(Integer, nullable=False)


class Snapshot(PlatformManagedMetaTable, Base):
    __tablename__ = "snap_app_snapshot"
    __metatable_identifier__ = "snap_app.snapshot"
    __metatable_namespace__ = "snap_app"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    label: Mapped[str] = mapped_column(String(40), nullable=False)


class Holding(PlatformManagedMetaTable, Base):
    __tablename__ = "snap_app_holding"
    __metatable_identifier__ = "snap_app.holding"
    __metatable_namespace__ = "snap_app"
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("snap_app_snapshot.id"), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(12), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
'''


@pytest.fixture
def application(tmp_path, monkeypatch):
    scaffold = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations", namespace=PACKAGE,
        metadata_ref=f"{PACKAGE}.models:Base.metadata", alembic_version_schema=None,
        alembic_version_table_name=f"{PACKAGE}_version", alembic_version_identifier=f"{PACKAGE}.version",
    )
    (scaffold.root.parent / "__init__.py").touch()
    (tmp_path / "src" / PACKAGE / "models.py").write_text(MODELS)
    (scaffold.root / "registry.py").write_text(
        f"from {PACKAGE}.models import Holding, Portfolio, Snapshot\n"
        "def metatable_provider_models():\n    return [Portfolio, Snapshot, Holding]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


@pytest.fixture
def borrowed(monkeypatch):
    """Record whether each SQLite statement list ran on the borrowed request transaction."""
    from metatables.api.backend.backends.sqlite_access import SQLiteAccess

    seen = []
    original = SQLiteAccess.connection

    def connection(self, identity, *, write, timeout):
        context = self.source.operation_context
        seen.append(context is not None and context.session is not None)
        return original(self, identity, write=write, timeout=timeout)

    monkeypatch.setattr(SQLiteAccess, "connection", connection)
    return seen


@pytest.mark.parametrize("api_runtime", ["sqlite", "sqlite_override", "postgresql"], indirect=True)
def test_snapshot_writes_commit_together_or_not_at_all(api_runtime, application, borrowed):
    from metatables.client.runtime_context import get_runtime_context
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]
    physical = MetaData()
    portfolio, snapshot, holding = (
        model.__table__.to_metadata(physical, schema=None)
        for model in (models.Portfolio, models.Snapshot, models.Holding)
    )
    holding_table = MetaTable.get(identifier="snap_app.holding")
    dialect = get_runtime_context().dialect

    def one(statement, operation="insert"):
        assert MetaTable.execute_operation(compile_sqlalchemy_statement(statement, operation=operation))["ok"]

    one(insert(portfolio).values([{"id": 1, "retired": 0}, {"id": 2, "retired": 0}]))
    one(insert(snapshot).values(id=1, label="old"))
    one(insert(holding).values(snapshot_id=1, symbol="OLD", quantity=5))

    def state():
        labels = MetaTable.get(identifier="snap_app.snapshot").run_query(
            f'SELECT label FROM "{snapshot.name}"')["results"]
        rows = holding_table.run_query(
            f'SELECT symbol, quantity FROM "{holding.name}" ORDER BY symbol')["results"]
        return [row["label"] for row in labels], [(row["symbol"], row["quantity"]) for row in rows]

    def snapshot_write(label="new", rows=(("A", 1), ("B", 2)), *, guards=(), between=()):
        steps = [
            GuardedStatement(
                select(portfolio.c.id).where(portfolio.c.id.in_([1, 2]), portfolio.c.retired == 0),
                expect_rows=2, label="live_portfolios",
            ),
            dialect_upsert(snapshot, {"id": 1, "label": label}, key_columns=["id"]),
            *between,
            delete(holding).where(holding.c.snapshot_id == 1),
            *guards,
            insert(holding)
            .values([{"snapshot_id": 1, "symbol": s, "quantity": q} for s, q in rows])
            .returning(holding.c.symbol, holding.c.quantity),
        ]
        return MetaTable.execute_transaction(compile_sqlalchemy_statements(steps, operation="upsert"))

    unchanged = (["old"], [("OLD", 5)])

    # A later statement fails: the header upsert and the delete before it roll back.
    with pytest.raises(BadRequestError) as error:
        snapshot_write(rows=(("A", 1), ("A", 2)))
    detail = error.value.payload["detail"]
    assert detail["code"] == "compiled_sql_database_error" and detail["statement_index"] == 3
    assert state() == unchanged

    # A guard misses: the typed error names the statement, and nothing is written.
    one(update(portfolio).where(portfolio.c.id == 2).values(retired=1), operation="update")
    with pytest.raises(MetaTableTransactionGuardError) as missed:
        snapshot_write()
    assert missed.value.status_code == 409 and missed.value.code == "compiled_sql_guard_failed"
    assert (missed.value.statement_index, missed.value.label) == (0, "live_portfolios")
    assert (missed.value.expect_rows, missed.value.row_count) == (2, 1)
    assert state() == unchanged
    one(update(portfolio).where(portfolio.c.id == 2).values(retired=0), operation="update")

    # A guard after writes counts the rows a DELETE changed and rolls the writes back.
    with pytest.raises(MetaTableTransactionGuardError) as missed:
        snapshot_write(guards=[GuardedStatement(
            delete(holding).where(holding.c.symbol == "MISSING"), expect_rows="at_least_one", label="must_delete")])
    assert (missed.value.statement_index, missed.value.row_count) == (3, 0)
    assert state() == unchanged

    # Caller SQL may not run transaction control inside the API's transaction.
    with pytest.raises(BadRequestError) as error:
        snapshot_write(between=[text("COMMIT")])
    detail = error.value.payload["detail"]
    assert detail["statement_index"] == 2
    if dialect == "sqlite":
        # SQLite's authorizer refuses COMMIT before it runs: every write rolls back.
        assert detail["code"] == "compiled_sql_database_error" and "not authorized" in detail["detail"]
        assert state() == unchanged
    else:
        # PostgreSQL runs it; the API stops before the next statement (ADR 0026).
        assert detail["code"] == "compiled_sql_transaction_ended"
        assert state() == (["new"], [("OLD", 5)])
        one(update(snapshot).where(snapshot.c.id == 1).values(label="old"), operation="update")

    # Everything holds: the last statement's rows return in execute_operation's shape.
    result = snapshot_write()
    assert sorted((row["symbol"], row["quantity"]) for row in result["rows"]) == [("A", 1), ("B", 2)]
    assert set(result) == {"ok", "operation", "dialect", "row_count", "rows", "truncated", "max_rows",
                           "pagination", "data_source_uid", "index_statistics"}
    assert result["index_statistics"] == {}  # No time-index table was written (MetaTables #117).
    assert result["operation"] == "upsert" and result["row_count"] == 2 and result["truncated"] is False
    assert state() == (["new"], [("A", 1), ("B", 2)])
    if dialect == "sqlite":
        assert borrowed and all(borrowed), "The local API runs statement lists on the request transaction"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_the_route_refuses_reads_long_lists_and_engines_without_the_check(api_runtime, monkeypatch):
    import requests

    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    from metatables.client.runtime_context import get_runtime_context

    context = get_runtime_context()
    body = {"dialect": "sqlite", "operation": "insert", "data_source_uid": context.data_source["uid"],
            "statements": [{"sql": "SELECT 1", "paramstyle": "qmark"}]}

    def post(**changes):
        return requests.post(f"{api_runtime.url}/meta-tables/execute-transaction/",
                             headers=api_runtime.headers(), json={**body, **changes}, timeout=10)

    assert post().status_code == 200
    assert post(operation="select").status_code == 422
    assert post(statements=body["statements"] * 33).status_code == 422
    assert post(statements=[{**body["statements"][0], "expect_rows": True}]).status_code == 422
    assert post(statements=[{**body["statements"][0], "paramstyle": "pyformat"}]).json()["detail"] \
        == "compiled_sql_dialect_mismatch"
    # A client before 0.1.71 compiled SQLite with named parameters (#121).
    assert post(statements=[{**body["statements"][0], "paramstyle": "named"}]).json()["detail"] \
        == "compiled_sql_dialect_mismatch"
    assert post(statements=[{**body["statements"][0], "expect_rows": 0, "label": "none"}]).json()[
        "detail"]["code"] == "compiled_sql_guard_failed"
    monkeypatch.setattr(SQLiteAccess, "statement_lists", False)
    refused = post()
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "compiled_sql_statement_list_unsupported"
