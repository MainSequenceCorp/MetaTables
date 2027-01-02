"""A failed SQLite migration leaves the database as it found it (issue #128)."""

import importlib
from uuid import UUID

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from metatables.client.runtime_context import get_runtime_context
from metatables.compiled_sql.sqlite import DRIVER
from metatables.migrations import alembic_config_for_provider
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "migration_transaction"
VERSION_TABLE = f"{PACKAGE}__version"
ORPHAN = """
    op.create_table("parent", sa.Column("id", sa.Integer, primary_key=True))
    op.create_table("child", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("parent_id", sa.Integer, sa.ForeignKey("parent.id")))
    op.execute("INSERT INTO child VALUES (1, 999)")
"""
REPAIR = """
    op.execute("DELETE FROM child")
"""
UNRELATED = """
    op.create_table("unrelated", sa.Column("id", sa.Integer, primary_key=True))
"""
BROKEN = """
    op.execute("INSERT INTO no_such_table VALUES (1)")
"""
CLEAN = """
    op.create_table("parent", sa.Column("id", sa.Integer, primary_key=True))
    op.create_table("child", sa.Column("id", sa.Integer, primary_key=True),
                    sa.Column("parent_id", sa.Integer, sa.ForeignKey("parent.id")))
    op.execute("INSERT INTO parent VALUES (1)")
    op.execute("INSERT INTO child VALUES (1, 1)")
"""
ORPHAN_THROUGH_REBUILD = """
    op.alter_column("child", "parent_id", existing_type=sa.Integer(), nullable=False)
    op.execute("DELETE FROM parent")
"""


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


def write(root, number, upgrade, downgrade="    pass\n"):
    folder = root / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
    previous = f'"{number - 1:04d}"' if number > 1 else "None"
    (folder / f"{number:04d}_step.py").write_text(
        "import sqlalchemy as sa\nfrom alembic import op\n\n"
        f'revision = "{number:04d}"\ndown_revision = {previous}\n'
        "branch_labels = depends_on = None\n\n"
        f"def upgrade():\n{upgrade}\ndef downgrade():\n{downgrade}"
    )


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'application.sqlite'}")
    yield engine
    engine.dispose()


def migrate(provider, database, operation="upgrade", revision="head"):
    config = alembic_config_for_provider(provider, sqlalchemy_url=str(database.url))
    getattr(command, operation)(config, revision)


def recorded(database, provider):
    with database.connect() as connection:
        if not inspect(connection).has_table(VERSION_TABLE):
            return []
        return connection.exec_driver_sql(
            f"SELECT version_num FROM {VERSION_TABLE}"
        ).scalars().all()


@pytest.mark.parametrize("later", [[], [UNRELATED]], ids=["one-revision", "several-revisions"])
def test_dangling_key_rolls_back_every_revision(provider, database, tmp_path, later):
    for number, upgrade in enumerate([ORPHAN, *later], start=1):
        write(tmp_path, number, upgrade)
    with pytest.raises(RuntimeError, match="foreign-key violations in: child"):
        migrate(provider, database)
    assert inspect(database).get_table_names() == []
    # The revision was not recorded, so it can be fixed and run again.
    write(tmp_path, 1, CLEAN)
    migrate(provider, database)
    assert recorded(database, provider) == [f"{1 + len(later):04d}"]


def test_failure_keeps_what_an_earlier_upgrade_applied(provider, database, tmp_path):
    write(tmp_path, 1, CLEAN)
    migrate(provider, database)
    write(tmp_path, 2, ORPHAN_THROUGH_REBUILD)
    with pytest.raises(RuntimeError, match="foreign-key violations in: child"):
        migrate(provider, database)
    assert recorded(database, provider) == ["0001"]
    with database.connect() as connection:
        assert connection.exec_driver_sql("SELECT * FROM parent").all() == [(1,)]
        assert connection.exec_driver_sql("SELECT * FROM child").all() == [(1, 1)]
        columns = inspect(connection).get_columns("child")
    assert [c["nullable"] for c in columns if c["name"] == "parent_id"] == [True]


def test_failed_statement_rolls_back_the_revisions_before_it(provider, database, tmp_path):
    write(tmp_path, 1, CLEAN)
    write(tmp_path, 2, BROKEN)
    with pytest.raises(Exception, match="no_such_table"):
        migrate(provider, database)
    assert inspect(database).get_table_names() == []


def test_failed_downgrade_rolls_back(provider, database, tmp_path):
    write(tmp_path, 1, CLEAN)
    write(tmp_path, 2, UNRELATED, downgrade='    op.execute("DELETE FROM parent")\n')
    migrate(provider, database)
    with pytest.raises(RuntimeError, match="foreign-key violations in: child"):
        migrate(provider, database, "downgrade", "0001")
    assert recorded(database, provider) == ["0002"]


def test_a_later_revision_may_repair_the_key_before_commit(provider, database, tmp_path):
    write(tmp_path, 1, ORPHAN)
    write(tmp_path, 2, REPAIR)
    migrate(provider, database)
    assert recorded(database, provider) == ["0002"]


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_runtime_upgrade_rolls_back_and_does_not_finalize(
    api_runtime, provider, tmp_path, monkeypatch
):
    write(tmp_path, 1, ORPHAN)
    monkeypatch.setattr(
        type(provider),
        "finalize_metatable_catalog",
        lambda *args, **kwargs: pytest.fail("A rolled-back migration is never finalized"),
    )
    with pytest.raises(RuntimeError, match="foreign-key violations in: child"):
        run_migration(provider)
    uid = UUID(get_runtime_context().data_source["uid"])
    source = api_runtime.app.state.runtime.data_sources.get(uid)
    engine = create_engine(f"sqlite:///{source.connection.path}")
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert not tables & {"parent", "child", VERSION_TABLE}


@pytest.mark.parametrize("later", [[], [UNRELATED]], ids=["last", "followed"])
def test_a_revisions_own_commit_loses_nothing_after_it(provider, database, tmp_path, later):
    for number, upgrade in enumerate([CLEAN + "    op.get_bind().commit()\n", *later], start=1):
        write(tmp_path, number, upgrade)
    migrate(provider, database)
    assert recorded(database, provider) == [f"{1 + len(later):04d}"]
    assert inspect(database).has_table("unrelated") is bool(later)


def test_a_callers_connection_keeps_each_recorded_revision(provider, database, tmp_path):
    # pysqlite without MetaTables' BEGIN commits DDL as it runs, so a revision whose
    # tables stay must stay recorded.
    write(tmp_path, 1, UNRELATED)
    write(tmp_path, 2, BROKEN)
    config = alembic_config_for_provider(provider, sqlalchemy_url=str(database.url))
    with database.connect() as connection:  # one that would name the tables wrongly
        config.attributes["connection"] = connection
        with pytest.raises(RuntimeError, match="does not know namespaces.*sqlite.metatables:"):
            command.upgrade(config, "head")
    engine = create_engine(database.url.set(drivername=DRIVER))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        with pytest.raises(Exception, match="no_such_table"):
            command.upgrade(config, "head")
    engine.dispose()
    assert inspect(database).has_table("unrelated")
    assert recorded(database, provider) == ["0001"]
