"""A key into another namespace survives every change a revision makes on SQLite (ADR 0042).

SQLite changes a table by rebuilding it, and Alembic gives every copied key the rebuilt
table's own schema.
"""

import importlib
import io
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package

PACKAGE = "keyed_sales"
LEDGER, SALES = ("account_id", "ledger__account"), ("seller_id", "sales__account")


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    root = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations",
        namespace="sales", metadata_ref=f"{PACKAGE}.models:metadata").root
    (root.parent / "__init__.py").touch()
    (root.parent / "models.py").write_text("from sqlalchemy import MetaData\nmetadata = MetaData()\n")
    importlib.invalidate_caches()
    provider = importlib.import_module(f"{PACKAGE}.migrations").migration
    # A kept connection would answer PRAGMA foreign_key_list from before a revision.
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'application.sqlite'}", poolclass=sa.NullPool)

    class Application:
        count = 0

        def config(self, target=None, output=None):
            return alembic_config_for_provider(
                replace(provider, target_metadata=target) if target is not None else provider,
                sqlalchemy_url=str(engine.url), stdout=io.StringIO(), output_buffer=output)

        def author(self, *columns, ledger=True):
            """Autogenerate ``sales.order`` with these columns, and return the revision's code."""
            metadata = sa.MetaData()
            for schema in ("sales", "ledger") if ledger else ("sales",):
                sa.Table("account", metadata, sa.Column("id", sa.Integer, primary_key=True), schema=schema)
            sa.Table("order", metadata, sa.Column("id", sa.Integer, primary_key=True), *columns, schema="sales")
            self.metadata, self.count = metadata, self.count + 1
            script = command.revision(self.config(metadata), autogenerate=True, rev_id=f"{self.count:04d}")
            return Path(script.path).read_text()

        def upgrade(self):
            command.upgrade(self.config(self.metadata), "head")

        def downgrade(self):
            command.downgrade(self.config(self.metadata), "-1")

        def keys(self):
            with engine.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
                return {(row["from"], row["table"]) for row in connection.exec_driver_sql(
                    "PRAGMA foreign_key_list(sales__order)").mappings()}

        def execute(self, statement):
            with engine.begin() as connection:
                result = connection.exec_driver_sql(statement)
                return result.scalar() if result.returns_rows else None

    yield Application()
    engine.dispose()
    for name in [name for name in sys.modules if name.split(".")[0] == PACKAGE]:
        del sys.modules[name]


def account(**options):
    return sa.Column("account_id", sa.ForeignKey("ledger.account.id"), **options)


def seller():
    return sa.Column("seller_id", sa.ForeignKey("sales.account.id"))


def parent():
    return sa.Column("parent_id", sa.ForeignKey("sales.order.id"))


def test_a_rebuilt_table_keeps_each_key_on_its_own_target(application):
    """Both schemas have an ``account``, so a wrong target would exist and go unnoticed."""
    application.author(account(), seller(), parent(), sa.Column("note", sa.String(10)))
    application.upgrade()
    application.execute("INSERT INTO ledger__account VALUES (1)")
    application.execute("INSERT INTO sales__order VALUES (1, 1, NULL, NULL, 'kept')")
    expected = {LEDGER, SALES, ("parent_id", "sales__order")}
    assert application.keys() == expected
    application.author(account(nullable=False), seller(), parent(), sa.Column("note", sa.String(20)))
    application.upgrade()
    assert application.keys() == expected
    application.downgrade()
    assert application.keys() == expected
    assert application.execute("SELECT note FROM sales__order") == "kept"
    application.upgrade()
    assert "pass" in application.author(
        account(nullable=False), seller(), parent(), sa.Column("note", sa.String(20))).split("def upgrade")[1]


def test_a_key_into_another_namespace_is_added_to_an_existing_table(application):
    application.author(seller())
    application.upgrade()
    assert "referent_schema='ledger'" in application.author(seller(), account())
    application.upgrade()
    assert application.keys() == {LEDGER, SALES}
    application.downgrade()
    assert application.keys() == {SALES}


def test_the_last_key_into_a_namespace_is_restored_by_its_downgrade(application):
    """No model names ``ledger`` any more; only the earlier revision still does."""
    application.author(account())
    application.upgrade()
    revision = application.author(sa.Column("account_id", sa.Integer), ledger=False)
    assert "'account', ['account_id'], ['id'], referent_schema='ledger'" in revision
    application.upgrade()
    assert application.keys() == set()
    application.downgrade()
    assert application.keys() == {LEDGER}


def test_printed_sql_names_the_tables_as_the_file_does(application):
    application.author(account(index=True))
    printed = io.StringIO()
    command.upgrade(application.config(application.metadata, output=printed), "head", sql=True)
    assert 'CREATE TABLE "sales__order"' in printed.getvalue()
    assert 'REFERENCES "ledger__account" (id)' in printed.getvalue()
    assert "sales.order" not in printed.getvalue()
