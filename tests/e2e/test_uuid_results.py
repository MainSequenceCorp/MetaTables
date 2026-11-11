"""Uuid result columns return dashed through the real client and API (ADR 0027, MetaTables #103).

An application migrates a table with ``Uuid`` columns. ``execute_operation`` and
``execute_transaction`` return them as dashed text, as PostgreSQL does, although SQLite
stores 32 hex characters. The PostgreSQL case runs only with the disposable cluster of
`scripts/test_postgresql.py`.
"""

from __future__ import annotations

import importlib
import sys
import uuid

import pytest
from sqlalchemy import MetaData, insert, select, update

from metatables import MetaTable
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement, compile_sqlalchemy_statements
from metatables.migrations.scaffold import scaffold_migration_package
from tests.e2e.test_application_owned_migrations import author, forget
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "uid_app"
MODELS = '''
import uuid

from sqlalchemy import MetaData, String, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from metatables import PlatformManagedMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Position(PlatformManagedMetaTable, Base):
    __tablename__ = "uid_app_position"
    __metatable_identifier__ = "uid_app.position"
    __metatable_namespace__ = "uid_app"
    uid: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    account_uid: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    symbol: Mapped[str] = mapped_column(String(12), nullable=False)
'''
POSITION = uuid.UUID("95dcdfeb-f8c0-4b33-b942-4ecc3fc73431")
ACCOUNT = uuid.UUID("0f3c2b7e-5d41-4c1a-9e57-3a1f0d6b8c22")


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
        f"from {PACKAGE}.models import Position\n"
        "def metatable_provider_models():\n    return [Position]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


@pytest.mark.parametrize("api_runtime", ["sqlite", "sqlite_override", "postgresql"], indirect=True)
def test_uuid_results_are_dashed_on_every_engine(api_runtime, application):
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    model = sys.modules[f"{PACKAGE}.models"].Position
    position = model.__table__.to_metadata(MetaData(), schema=None)
    dashed = {"uid": str(POSITION), "account_uid": str(ACCOUNT)}

    inserted = MetaTable.execute_operation(compile_sqlalchemy_statement(
        insert(position).values(uid=POSITION, account_uid=ACCOUNT, symbol="A")
        .returning(position.c.uid, position.c.account_uid),
        operation="insert",
    ))
    assert inserted["rows"] == [dashed]
    # A UUID sent as hex text finds the row and returns dashed (#101, #103).
    selected = MetaTable.execute_operation(compile_sqlalchemy_statement(
        select(position.c.uid, position.c.account_uid).where(position.c.account_uid == ACCOUNT.hex),
        operation="select",
    ))
    assert selected["rows"] == [dashed]
    listed = MetaTable.execute_transaction(compile_sqlalchemy_statements(
        [update(position).values(symbol="B").where(position.c.uid == POSITION).returning(position.c.uid,
                                                                                        position.c.account_uid)],
        operation="update",
    ))
    assert listed["rows"] == [dashed]
