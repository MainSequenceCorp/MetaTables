"""A revision on SQLite never truncates the values it copies (issue #135)."""

import importlib
import io
import sys
from dataclasses import replace

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import postgresql

from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package

PACKAGE = "value_preservation"
UUID_HEX = "3f2a1b4c5d6e4f708192a3b4c5d6e7f8"


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    root = scaffold_migration_package(
        code_repository_root=tmp_path,
        package=PACKAGE,
        module=f"{PACKAGE}.migrations",
        namespace=PACKAGE,
        metadata_ref=f"{PACKAGE}.models:metadata",
    ).root
    (root.parent / "__init__.py").touch()
    (root.parent / "models.py").write_text("from sqlalchemy import MetaData\nmetadata = MetaData()\n")
    importlib.invalidate_caches()
    provider = importlib.import_module(f"{PACKAGE}.migrations").migration
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'application.sqlite'}")

    class Application:
        revisions = 0

        def author(self, *columns):
            metadata = sa.MetaData()
            sa.Table("thing", metadata, sa.Column("id", sa.Integer, primary_key=True), *columns)
            self.revisions += 1
            config = alembic_config_for_provider(
                replace(provider, target_metadata=metadata),
                sqlalchemy_url=str(engine.url),
                stdout=io.StringIO(),
            )
            script = command.revision(config, autogenerate=True, rev_id=f"{self.revisions:04d}")
            with open(script.path) as revision:
                return revision.read().split("def upgrade()")[1].split("def downgrade()")[0]

        def migrate(self, operation="upgrade", revision="head"):
            config = alembic_config_for_provider(
                provider, sqlalchemy_url=str(engine.url), stdout=io.StringIO()
            )
            getattr(command, operation)(config, revision)

        def execute(self, sql, *values):
            with engine.begin() as connection:
                result = connection.exec_driver_sql(sql, values)
                return result.all() if result.returns_rows else None

    yield Application()
    engine.dispose()
    for module in list(sys.modules):
        if module.split(".")[0] == PACKAGE:
            sys.modules.pop(module)


@pytest.mark.parametrize(
    "kind, value",
    [(sa.UUID(), UUID_HEX), (postgresql.UUID(), UUID_HEX), (postgresql.DOUBLE_PRECISION(), 1.25)],
    ids=["generic-uuid", "dialect-uuid", "double-precision"],
)
def test_an_unrelated_change_keeps_the_column_and_its_values(application, kind, value):
    column = lambda: sa.Column("value", kind)  # noqa: E731
    application.author(column())
    application.migrate()
    application.execute("INSERT INTO thing (id, value) VALUES (1, ?)", value)
    upgrade = application.author(column(), sa.Column("note", sa.String(20)))
    assert "note" in upgrade and "alter_column" not in upgrade
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [(value,)]
    # A rebuild keeps the declared type, so the next revision has no type change either.
    upgrade = application.author(column(), sa.Column("note", sa.String(20), server_default="x"))
    assert "type_=" not in upgrade
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [(value,)]


CHANGES = {
    "text-to-datetime": (sa.Text(), sa.DateTime(), "2026-11-22 10:20:30"),
    "text-to-timestamp": (sa.Text(), sa.TIMESTAMP(timezone=True), "2026-11-22 10:20:30+00:00"),
    "text-to-date": (sa.Text(), sa.Date(), "2026-11-22"),
    "text-to-time": (sa.Text(), sa.Time(), "10:20:30"),
    "text-to-uuid": (sa.Text(), sa.UUID(), UUID_HEX),
    "date-to-datetime": (sa.Date(), sa.DateTime(), "2026-11-22"),
    "datetime-to-date": (sa.DateTime(), sa.Date(), "2026-11-22 10:20:30"),
    "text-to-interval": (sa.Text(), sa.Interval(), "1970-01-02 00:00:00"),
    "text-to-json": (sa.Text(), sa.JSON(), '{"a": 1}'),
}


@pytest.mark.parametrize("before, after, value", CHANGES.values(), ids=CHANGES)
def test_a_type_change_copies_values_instead_of_truncating_them(application, before, after, value):
    application.author(sa.Column("value", before))
    application.migrate()
    application.execute("INSERT INTO thing (id, value) VALUES (1, ?)", value)
    application.author(sa.Column("value", after))
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [(value,)]
    application.migrate("downgrade", "0001")
    assert application.execute("SELECT value FROM thing") == [(value,)]


@pytest.mark.parametrize(
    "value",
    ["12345678901244567890123456789012", "1234567890124456e890123456789012"],
    ids=["digits", "exponent"],
)
def test_a_uuid_that_looks_like_a_number_is_stored_as_written(application, value):
    application.author(sa.Column("value", sa.UUID()))
    application.migrate()
    application.execute("INSERT INTO thing (id, value) VALUES (1, ?)", value)
    assert application.execute("SELECT value FROM thing") == [(value,)]


def test_a_table_already_declared_uuid_keeps_its_values_and_is_healed_by_a_rebuild(application):
    application.author(sa.Column("other", sa.Integer))
    application.migrate()
    application.execute("DROP TABLE thing")
    # As 0.1.73 and earlier created it.
    application.execute("CREATE TABLE thing (id INTEGER NOT NULL PRIMARY KEY, other INTEGER, value UUID)")
    application.execute("INSERT INTO thing (id, value) VALUES (1, ?)", UUID_HEX)
    upgrade = application.author(sa.Column("other", sa.BigInteger), sa.Column("value", sa.UUID()))
    assert "alter_column('value'" not in upgrade
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [(UUID_HEX,)]
    declared = {row[1]: row[2] for row in application.execute("PRAGMA table_info(thing)")}
    assert declared["value"] == "CHAR(32)"


def test_a_value_that_cannot_convert_is_kept_not_zeroed(application):
    application.author(sa.Column("value", sa.Text()))
    application.migrate()
    application.execute("INSERT INTO thing (id, value) VALUES (1, 'not a number')")
    application.author(sa.Column("value", sa.Integer()))
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [("not a number",)]


@pytest.mark.parametrize(
    "before, after, value, stored",
    [(sa.Text(), sa.Integer(), "12", 12), (sa.Integer(), sa.String(), 12, "12"),
     (sa.Text(), sa.Numeric(), "12.5", 12.5)],
    ids=["text-to-integer", "integer-to-string", "text-to-numeric"],
)
def test_a_numeric_or_text_conversion_still_converts(application, before, after, value, stored):
    application.author(sa.Column("value", before))
    application.migrate()
    application.execute("INSERT INTO thing (id, value) VALUES (1, ?)", value)
    application.author(sa.Column("value", after))
    application.migrate()
    assert application.execute("SELECT value FROM thing") == [(stored,)]


REBUILT = {
    "expression": "CREATE UNIQUE INDEX kept ON thing (lower(name))",
    "descending": "CREATE INDEX kept ON thing (number DESC)",
    "collated": "CREATE INDEX kept ON thing (name COLLATE NOCASE)",
    "predicate-on-two-lines": (
        "CREATE UNIQUE INDEX kept ON thing (number)\n WHERE number > 0\n AND name IS NOT NULL"
    ),
    "trigger": "CREATE TRIGGER kept AFTER INSERT ON thing BEGIN SELECT 1; END",
}


@pytest.mark.parametrize("sql", REBUILT.values(), ids=REBUILT)
def test_a_rebuild_keeps_indexes_and_triggers_as_they_were(application, tmp_path, sql):
    columns = lambda: (sa.Column("name", sa.Text), sa.Column("number", sa.Integer))  # noqa: E731
    application.author(*columns())
    application.migrate()
    application.execute(sql)
    folder = tmp_path / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
    (folder / "0002_default.py").write_text(
        'from alembic import op\nrevision = "0002"\ndown_revision = "0001"\n'
        "branch_labels = depends_on = None\n"
        "def upgrade():\n"
        '    op.alter_column("thing", "name", server_default="x")\n'
        "def downgrade():\n    pass\n"
    )
    application.migrate()
    assert application.execute("SELECT sql FROM sqlite_master WHERE name = 'kept'") == [(sql,)]


def test_a_rebuild_follows_a_renamed_column_into_an_index(application, tmp_path):
    application.author(sa.Column("name", sa.Text))
    application.migrate()
    application.execute("CREATE UNIQUE INDEX kept ON thing (lower(name))")
    folder = tmp_path / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
    (folder / "0002_rename.py").write_text(
        'from alembic import op\nrevision = "0002"\ndown_revision = "0001"\n'
        "branch_labels = depends_on = None\n"
        "def upgrade():\n"
        '    op.alter_column("thing", "name", new_column_name="title")\n'
        "def downgrade():\n    pass\n"
    )
    application.migrate()
    [(sql,)] = application.execute("SELECT sql FROM sqlite_master WHERE name = 'kept'")
    assert "title" in sql and "lower" in sql


def test_a_rebuild_drops_an_index_with_its_column(application):
    application.author(sa.Column("name", sa.Text))
    application.migrate()
    application.execute("CREATE UNIQUE INDEX kept ON thing (lower(name))")
    application.author()
    application.migrate()
    assert application.execute("SELECT sql FROM sqlite_master WHERE name = 'kept'") == []


CHECKED = {
    "kept": ("number >= 0", '"number", server_default="1"', "number >= 0"),
    "with-a-colon": ("name <> '12 :30'", '"number", server_default="1"', "name <> '12 :30'"),
    "renamed": ("number >= 0", '"number", new_column_name="amount"', '"amount" >= 0'),
    "retyped": ("number >= 0", '"number", type_=sa.BigInteger()', "number >= 0"),
}


@pytest.mark.parametrize("check, change, expected", CHECKED.values(), ids=CHECKED)
def test_a_rebuild_keeps_an_unnamed_check(application, tmp_path, check, change, expected):
    application.author(sa.Column("other", sa.Integer))
    application.migrate()
    application.execute("DROP TABLE thing")
    application.execute(
        f"CREATE TABLE thing (id INTEGER PRIMARY KEY, number INTEGER, name TEXT, CHECK ({check}))"
    )
    folder = tmp_path / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
    (folder / "0002_change.py").write_text(
        'import sqlalchemy as sa\nfrom alembic import op\nrevision = "0002"\n'
        'down_revision = "0001"\nbranch_labels = depends_on = None\n'
        f'def upgrade():\n    op.alter_column("thing", {change})\n'
        "def downgrade():\n    pass\n"
    )
    application.migrate()
    [(sql,)] = application.execute("SELECT sql FROM sqlite_master WHERE name = 'thing'")
    assert f"CHECK ({expected})" in sql


def test_a_rebuild_drops_an_unnamed_check_with_its_column(application):
    application.author(sa.Column("other", sa.Integer))
    application.migrate()
    application.execute("DROP TABLE thing")
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, other INTEGER, gone INTEGER, CHECK (gone >= 0))"
    )
    application.author(sa.Column("other", sa.Integer))
    application.migrate()
    [(sql,)] = application.execute("SELECT sql FROM sqlite_master WHERE name = 'thing'")
    assert "gone" not in sql
