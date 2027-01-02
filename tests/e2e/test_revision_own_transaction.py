"""A revision's own commit() loses nothing; its rollback() is never recorded (issue #128).

No server is used. The ``pg`` paths run psycopg2's dialect and Alembic's PostgreSQL
implementation over a transactional SQLite file that stands in for the driver. They test
who begins, commits and rolls back, and say nothing about PostgreSQL's SQL.
"""

import importlib
import re
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from metatables.compiled_sql.sqlite import DRIVER
from metatables.migrations import (
    AlembicMetaTableMigration,
    PreparedAlembicMetaTableMigration,
    alembic_config_for_provider,
    runner,
)
from metatables.migrations import connection as migration_connection
from tests.e2e.test_application_owned_migrations import forget, scaffold_provider

PACKAGE = "own_transaction"


class StandInCursor:
    def __init__(self, connection):
        self.connection, self.cursor = connection, connection.database.cursor()

    def execute(self, sql, parameters=None):
        parameters = dict(parameters or {})
        if "current_schemas" in sql:
            sql, parameters = "SELECT 'public'", {}
        elif "transaction isolation level" in sql:
            sql, parameters = "SELECT 'read committed'", {}
        elif "pg_catalog.pg_class" in sql:  # has_table
            name = next(v for key, v in parameters.items() if key.startswith("table_name"))
            if PACKAGE in parameters.values():
                name = f"{PACKAGE}__{name}"
            sql = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = :name"
            parameters = {"name": name}
        else:
            # The stand-in file has no schemas, so it stores them in the name, as SQLite does.
            sql = re.sub(r"%\((\w+)\)s", r":\1", sql.replace("public.", "").replace(f"{PACKAGE}.", f"{PACKAGE}__"))
        if not self.connection.autocommit and not self.connection.database.in_transaction:
            self.connection.database.execute("BEGIN")  # as psycopg2 does, before DDL too
        self.cursor.execute(sql, parameters)

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class StandInConnection:
    def __init__(self, path):
        self.database, self.notices = sqlite3.connect(path, isolation_level=None), []
        self.autocommit, self.isolation_level = False, None

    def set_isolation_level(self, level):
        self.isolation_level = level
    def cursor(self, *_args, **_kwargs):
        return StandInCursor(self)

    def commit(self):
        self.database.commit()

    def rollback(self):
        self.database.rollback()

    def close(self):
        self.database.close()


def stand_in_engine(path):
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=lambda: StandInConnection(path),
        poolclass=NullPool,
        _initialize=False,  # nothing here to ask for a server version
    )
    engine.dialect.default_schema_name = "public"
    engine.dialect.server_version_info = (17, 0)
    engine.dialect.default_isolation_level = "READ COMMITTED"
    engine.dialect._on_connect_isolation_level = None
    return engine


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    provider = importlib.import_module(f"{PACKAGE}.migrations").migration
    provider.metatable_models = ()
    yield provider
    forget([PACKAGE])


@pytest.fixture
def path(tmp_path):
    return tmp_path / "application.sqlite"


def table(name):
    return f'    op.execute("CREATE TABLE {name} (id INTEGER)")\n'


COMMIT = "    op.get_bind().commit()\n"
ROLLBACK = "    op.get_bind().rollback()\n"
SESSION_ROLLBACK = """    session = sa.orm.Session(bind=op.get_bind())
    session.execute(sa.text("SELECT 1"))
    session.rollback()
"""


def write(root, *upgrades, first=1, downgrade="    pass\n"):
    folder = root / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
    for number, upgrade in enumerate(upgrades, start=first):
        previous = f'"{number - 1:04d}"' if number > 1 else "None"
        (folder / f"{number:04d}_step.py").write_text(
            "import sqlalchemy as sa\nimport sqlalchemy.orm\nfrom alembic import op\n\n"
            f'revision = "{number:04d}"\ndown_revision = {previous}\n'
            "branch_labels = depends_on = None\n\n"
            f"def upgrade():\n{upgrade}\ndef downgrade():\n{downgrade}"
        )


def state(path):
    with sqlite3.connect(path) as database:
        tables = {name for name, in database.execute("SELECT name FROM sqlite_master")}
        version = f"{PACKAGE}__version"
        recorded = (
            [row for row, in database.execute(f"SELECT version_num FROM {version}")]
            if version in tables
            else []
        )
    database.close()
    return tables, recorded


@pytest.fixture(params=["pg-runner", "pg-url", "pg-connection", "sqlite-url", "sqlite-connection"])
def migrate(request, provider, path, monkeypatch):
    """Every way into the environment; returns the revision the runner reported, if it ran."""
    how = request.param
    url = "postgresql://" if how.startswith("pg") else f"sqlite:///{path}"
    if how in {"pg-runner", "pg-url"}:
        monkeypatch.setattr(
            migration_connection, "create_engine", lambda *_args, **_kwargs: stand_in_engine(path)
        )

    @contextmanager
    def prepared(*_args, **_kwargs):
        yield (
            PreparedAlembicMetaTableMigration(data_source_uid="stand-in", meta_table_uids=[]),
            alembic_config_for_provider(provider, sqlalchemy_url=url),
        )

    def finalize(self, *, alembic_revision, **_kwargs):
        return SimpleNamespace(model_dump=lambda **_: {"alembic_revision": alembic_revision})

    def run(operation="upgrade", revision="head"):
        if how == "pg-runner":
            with monkeypatch.context() as patch:
                patch.setattr(runner, "prepared_migration", prepared)
                patch.setattr(AlembicMetaTableMigration, "finalize_metatable_catalog", finalize)
                return runner.run_migration(provider, operation=operation, revision=revision)[
                    "revision"
                ]
        config = alembic_config_for_provider(provider, sqlalchemy_url=url)
        if how.endswith("url"):
            getattr(command, operation)(config, revision)
            return None
        engine = stand_in_engine(path) if how.startswith("pg") else create_engine(f"{DRIVER}:///{path}")
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            getattr(command, operation)(config, revision)
        engine.dispose()
        return None

    return run


@pytest.mark.parametrize(
    "upgrades, tables",
    [
        ([table("a") + COMMIT], {"a"}),
        ([table("a") + COMMIT + table("b")], {"a", "b"}),
        ([table("a") + COMMIT, table("b")], {"a", "b"}),
        ([table("a"), table("b") + COMMIT, table("c")], {"a", "b", "c"}),
        ([table("a") + COMMIT, table("b") + COMMIT], {"a", "b"}),
    ],
    ids=["last", "work-after", "followed", "in-the-middle", "twice"],
)
def test_own_commit_loses_nothing(migrate, path, tmp_path, upgrades, tables):
    write(tmp_path, *upgrades)
    reported = migrate()
    present, recorded = state(path)
    head = f"{len(upgrades):04d}"
    assert tables <= present and recorded == [head]
    assert reported in (None, head)


@pytest.mark.parametrize(
    "upgrades",
    [
        [table("a") + ROLLBACK],
        [table("a") + ROLLBACK + table("b")],
        [table("a") + ROLLBACK, table("later")],
        [table("a") + COMMIT + table("b") + ROLLBACK],
        [table("a") + SESSION_ROLLBACK],
    ],
    ids=["last", "work-after", "followed", "after-own-commit", "session"],
)
def test_own_rollback_is_refused_and_not_recorded(migrate, path, tmp_path, upgrades):
    write(tmp_path, table("base"))
    migrate()
    write(tmp_path, *upgrades, first=2)
    with pytest.raises(RuntimeError, match=r"Revision 0002 rolled back"):
        migrate()
    present, recorded = state(path)
    assert "base" in present and "later" not in present
    assert recorded == ["0001"]


def test_own_rollback_on_downgrade_is_refused(migrate, path, tmp_path):
    write(tmp_path, table("a"))
    write(tmp_path, table("b"), first=2, downgrade='    op.execute("DROP TABLE b")\n' + ROLLBACK)
    migrate()
    with pytest.raises(RuntimeError, match=r"Revision 0002 rolled back"):
        migrate("downgrade", "0001")
    assert state(path)[1] == ["0002"]


def test_autocommit_block_works_after_an_earlier_revisions_commit(migrate, path, tmp_path):
    block = "    with op.get_context().autocommit_block():\n    " + table("b")
    write(tmp_path, table("a") + COMMIT, block)
    migrate()
    present, recorded = state(path)
    assert {"a", "b"} <= present and recorded == ["0002"]


def test_failure_after_an_own_commit_is_rolled_back_at_once(provider, path, tmp_path):
    write(tmp_path, table("a") + COMMIT, table("b") + '    op.execute("SELECT broken(")\n')
    config = alembic_config_for_provider(provider, sqlalchemy_url="postgresql://")
    engine = stand_in_engine(path)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        with pytest.raises(Exception, match="syntax|incomplete"):
            command.upgrade(config, "head")
        assert not connection.in_transaction()  # nothing left for the caller to commit
    present, recorded = state(path)
    assert "a" in present and "b" not in present and recorded == []


def test_key_check_still_rolls_back_what_follows_an_own_commit(provider, path, tmp_path):
    orphan = """    op.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    op.execute("CREATE TABLE child (parent_id INTEGER REFERENCES parent (id))")
    op.execute("INSERT INTO child VALUES (9)")
"""
    write(tmp_path, table("a") + COMMIT, orphan)
    config = alembic_config_for_provider(provider, sqlalchemy_url=f"sqlite:///{path}")
    with pytest.raises(RuntimeError, match="foreign-key violations in: child"):
        command.upgrade(config, "head")
    present, recorded = state(path)
    assert "a" in present and "child" not in present and recorded == []


def test_savepoint_rollback_is_allowed(migrate, path, tmp_path):
    recover = "    savepoint = op.get_bind().begin_nested()\n" + table("b") + "    savepoint.rollback()\n"
    write(tmp_path, table("a") + recover)
    migrate()
    present, recorded = state(path)
    assert "a" in present and recorded == ["0001"]


def test_a_callers_transaction_is_left_to_the_caller(provider, path, tmp_path):
    write(tmp_path, table("a"))
    config = alembic_config_for_provider(provider, sqlalchemy_url="postgresql://")
    engine = stand_in_engine(path)
    with engine.connect() as connection:
        transaction = connection.begin()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        assert transaction.is_active
        transaction.rollback()
        assert state(path) == (set(), [])
        # That rollback was the caller's and does not count against the next run.
        command.upgrade(config, "head")
    assert state(path)[1] == ["0001"]
