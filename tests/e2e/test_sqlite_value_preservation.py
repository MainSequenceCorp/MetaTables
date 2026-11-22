"""A revision on SQLite never truncates the values it copies (issue #135)."""

import importlib
import io
import re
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
            return self.author_from(metadata)

        def author_from(self, metadata):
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

    Application.engine = engine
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


@pytest.fixture
def revise(application, tmp_path):
    """Apply a hand-written revision after the one already applied."""

    def apply(upgrade):
        folder = tmp_path / "src" / PACKAGE / "migrations" / "versions" / PACKAGE
        (folder / "0002_by_hand.py").write_text(
            'import sqlalchemy as sa\nfrom alembic import op\nrevision = "0002"\n'
            'down_revision = "0001"\nbranch_labels = depends_on = None\n'
            f"def upgrade():\n{upgrade}def downgrade():\n    pass\n"
        )
        application.migrate()

    application.author(sa.Column("other", sa.Integer))
    application.migrate()
    application.execute("DROP TABLE thing")
    return apply


def test_a_dropped_column_named_like_a_type_or_collation_takes_only_what_uses_it(
    application, revise
):
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, number INTEGER, text TEXT, nocase TEXT, "
        "name TEXT, CHECK (CAST(number AS text) <> ''), "
        "CONSTRAINT named CHECK (name <> '' COLLATE nocase))"
    )
    kept = {
        "by_cast": "CREATE UNIQUE INDEX by_cast ON thing (CAST(number AS text))",
        "by_collation": "CREATE UNIQUE INDEX by_collation ON thing (name COLLATE nocase)",
    }
    for sql in kept.values():
        application.execute(sql)
    application.execute("CREATE INDEX by_text ON thing (text)")
    revise(
        '    with op.batch_alter_table("thing") as batch_op:\n'
        '        batch_op.drop_column("text")\n'
        '        batch_op.drop_column("nocase")\n'
    )
    stored = dict(application.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert {name: stored.get(name) for name in kept} == kept
    assert "by_text" not in stored
    assert "CAST(number AS text)" in stored["thing"] and "CONSTRAINT named" in stored["thing"]


def test_a_rename_changes_only_that_tables_column_in_a_trigger(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, name TEXT)")
    application.execute("CREATE TABLE log (name TEXT)")
    application.execute(
        "CREATE TRIGGER logged AFTER INSERT ON thing "
        "BEGIN INSERT INTO log (name) VALUES (NEW.name); END"
    )
    revise('    op.alter_column("thing", "name", new_column_name="title")\n')
    application.execute("INSERT INTO thing VALUES (1, 'x')")
    assert application.execute("SELECT name FROM log") == [("x",)]


def test_columns_that_take_each_others_names_take_their_indexes_along(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, a TEXT, b TEXT, c TEXT)")
    application.execute("CREATE UNIQUE INDEX lower_b ON thing (lower(b))")
    application.execute("CREATE UNIQUE INDEX lower_c ON thing (lower(c))")
    revise(
        '    with op.batch_alter_table("thing") as batch_op:\n'
        '        batch_op.drop_column("a")\n'
        '        batch_op.alter_column("b", new_column_name="a")\n'
    )
    stored = dict(application.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'"))
    assert re.search(r'lower\("?a"?\)', stored["lower_b"])
    assert "lower(c)" in stored["lower_c"]


def test_a_trigger_that_uses_a_dropped_column_is_refused(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, name TEXT, gone TEXT)")
    application.execute(
        "CREATE TRIGGER uses_gone AFTER INSERT ON thing BEGIN SELECT NEW.gone; END"
    )
    with pytest.raises(RuntimeError, match="uses_gone"):
        revise('    op.drop_column("thing", "gone")\n')
    assert application.execute("SELECT count(*) FROM pragma_table_info('thing')") == [(3,)]


def test_a_rename_reaches_a_named_check_and_a_predicate(application, revise):
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, number INTEGER, CONSTRAINT named CHECK (number >= 0))"
    )
    application.execute("CREATE UNIQUE INDEX positive ON thing (id) WHERE number > 0")
    revise('    op.alter_column("thing", "number", new_column_name="amount")\n')
    stored = dict(application.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert "amount" in stored["positive"] and "number" not in stored["positive"]
    assert re.search(r'CONSTRAINT named CHECK \("?amount"? >= 0\)', stored["thing"])


def test_a_rebuild_never_enforces_a_shortened_predicate(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, number INTEGER, name TEXT)")
    application.execute(
        "CREATE UNIQUE INDEX live ON thing (number)\n WHERE number > 0\n AND name IS NOT NULL"
    )
    # Duplicates the whole predicate allows and its first line alone would refuse.
    application.execute("INSERT INTO thing (number, name) VALUES (1, NULL), (1, NULL)")
    revise('    op.alter_column("thing", "name", server_default="x")\n')
    assert application.execute("SELECT count(*) FROM thing") == [(2,)]


def keys(application):
    rows = application.execute('SELECT "table", "from" FROM pragma_foreign_key_list(\'thing\')')
    return sorted(tuple(row) for row in rows)


def test_adding_a_second_key_on_a_column_keeps_the_first(application, revise):
    application.execute("CREATE TABLE one (id INTEGER PRIMARY KEY)")
    application.execute("CREATE TABLE two (id INTEGER PRIMARY KEY)")
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, value INTEGER, "
        "CONSTRAINT thing_value_fkey FOREIGN KEY (value) REFERENCES one (id))"
    )
    revise('    op.create_foreign_key(None, "thing", "two", ["value"], ["id"])\n')
    assert keys(application) == [("one", "value"), ("two", "value")]
    [(sql,)] = application.execute("SELECT sql FROM sqlite_master WHERE name = 'thing'")
    assert "thing_value_fkey1" in sql  # as PostgreSQL numbers it


def test_a_name_already_taken_is_refused_not_replaced(application, revise):
    application.execute("CREATE TABLE one (id INTEGER PRIMARY KEY)")
    application.execute("CREATE TABLE two (id INTEGER PRIMARY KEY)")
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, value INTEGER, "
        "CONSTRAINT taken FOREIGN KEY (value) REFERENCES one (id))"
    )
    with pytest.raises(ValueError, match="taken"):
        revise('    op.create_foreign_key("taken", "thing", "two", ["value"], ["id"])\n')
    assert keys(application) == [("one", "value")]


def test_dropping_by_a_default_name_never_loses_another_key(application, revise):
    application.execute("CREATE TABLE one (id INTEGER PRIMARY KEY)")
    application.execute("CREATE TABLE two (id INTEGER PRIMARY KEY)")
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, value INTEGER, "
        "FOREIGN KEY (value) REFERENCES one (id), FOREIGN KEY (value) REFERENCES two (id))"
    )
    # Which of the two PostgreSQL named thing_value_fkey cannot be told here.
    with pytest.raises(ValueError, match="thing_value_fkey"):
        revise('    op.drop_constraint("thing_value_fkey", "thing", type_="foreignkey")\n')
    assert keys(application) == [("one", "value"), ("two", "value")]


def test_dropping_another_constraint_keeps_keys_that_share_a_default_name(application, revise):
    application.execute("CREATE TABLE one (id INTEGER PRIMARY KEY)")
    application.execute("CREATE TABLE two (id INTEGER PRIMARY KEY)")
    application.execute(
        "CREATE TABLE thing (id INTEGER PRIMARY KEY, value INTEGER, CONSTRAINT named UNIQUE (value), "
        "FOREIGN KEY (value) REFERENCES one (id), FOREIGN KEY (value) REFERENCES two (id))"
    )
    revise('    op.drop_constraint("named", "thing", type_="unique")\n')
    assert keys(application) == [("one", "value"), ("two", "value")]


OTHER = '    op.alter_column("thing", "other", type_=sa.BigInteger())\n'
VALUE = '    op.alter_column("thing", "value", existing_type=sa.String(10), type_=sa.String(20))\n'
KEY = '    op.alter_column("thing", "id", existing_type=sa.Integer(), type_=sa.BigInteger())\n'
BOTH = ("INSERT INTO thing (value) VALUES ('A'), ('a')",)
UNCARRIED = {
    "collation": ("value TEXT COLLATE NOCASE UNIQUE", OTHER, BOTH),
    "collation-retyped": ("value VARCHAR(10) COLLATE NOCASE UNIQUE", VALUE, BOTH),
    "sized-unique": ("value VARCHAR(5) UNIQUE", OTHER, ("INSERT INTO thing (value) VALUES ('a'), ('a')",)),
    "unnamed-in-check": ("value VARCHAR(10), CHECK (value IN ('A', 'B'))", VALUE, BOTH),
    "compound-check": ("value VARCHAR(10), CHECK (value IN ('A', 'a') AND other > 0)", VALUE, (
        "INSERT INTO thing (value, other) VALUES ('A', -1)",
    )),
    "cascade": ("value INTEGER REFERENCES thing ON DELETE CASCADE", OTHER, (
        "INSERT INTO thing (id) VALUES (1)",
        "INSERT INTO thing (id, value) VALUES (2, 1)",
        "DELETE FROM thing WHERE id = 1",
        "SELECT count(*) FROM thing",
    )),
    "default-with-a-colon": ("value TEXT DEFAULT 'a :b'", OTHER, (
        "INSERT INTO thing DEFAULT VALUES",
        "SELECT value FROM thing",
    )),
    "check-with-a-colon": ("""value TEXT, CONSTRAINT named CHECK (value <> '{"a":1}')""", OTHER, (
        """INSERT INTO thing (value) VALUES ('{"a":1}')""",
    )),
    "untyped": ("value", OTHER, ("INSERT INTO thing (value) VALUES (1)", "SELECT typeof(value) FROM thing")),
    "computed": ("value INTEGER AS (other * (2 + 1)) STORED", OTHER, (
        "INSERT INTO thing (other) VALUES (2)",
        "SELECT value FROM thing",
    )),
    "integer-key": ("value TEXT", KEY, ("INSERT INTO thing (value) VALUES ('a')", "SELECT id FROM thing")),
}


def behavior(application, statements):
    """What SQLite does with the statements, which are then undone."""
    seen = []

    class Undo(Exception):
        pass

    engine = application.engine
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        connection.commit()
        try:
            with connection.begin():
                for sql in statements:
                    try:
                        result = connection.exec_driver_sql(sql)
                        seen.append(result.all() if result.returns_rows else None)
                    except sa.exc.IntegrityError as error:
                        seen.append(str(error.orig).split(":")[0])
                raise Undo
        except Undo:
            pass
        connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    return seen


@pytest.mark.parametrize("column, change, statements", UNCARRIED.values(), ids=UNCARRIED)
def test_a_rebuild_keeps_what_reflection_does_not_tell(
    application, revise, column, change, statements
):
    application.execute(f"CREATE TABLE thing (id INTEGER PRIMARY KEY, other INTEGER, {column})")
    before = behavior(application, statements)
    revise(change)
    assert behavior(application, statements) == before


@pytest.mark.parametrize("change", [OTHER, KEY], ids=["another-column", "the-key"])
def test_a_rebuild_never_hands_out_an_id_again(application, revise, change):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY AUTOINCREMENT, other INTEGER)")
    application.execute("INSERT INTO thing (id) VALUES (50)")
    application.execute("DELETE FROM thing")
    revise(change)
    application.execute("INSERT INTO thing DEFAULT VALUES")
    assert application.execute("SELECT id FROM thing") == [(51,)]


REFUSED = {
    "conflict-clause": ("value TEXT NOT NULL ON CONFLICT REPLACE DEFAULT 'x'", "ON CONFLICT"),
    "collated-constraint": ("value TEXT, UNIQUE (value COLLATE NOCASE)", "COLLATE"),
    "inline-deferrable": (
        "value INTEGER REFERENCES thing (id) DEFERRABLE INITIALLY DEFERRED",
        "DEFERRABLE",
    ),
    "ambiguous-action": (
        "value INTEGER, FOREIGN KEY (value) REFERENCES thing (id), "
        "FOREIGN KEY (value) REFERENCES thing (id) ON DELETE CASCADE",
        "action",
    ),
}


@pytest.mark.parametrize("column, lost", REFUSED.values(), ids=REFUSED)
def test_a_rebuild_refuses_what_it_cannot_keep(application, revise, column, lost):
    sql = f"CREATE TABLE thing (id INTEGER PRIMARY KEY, other INTEGER, {column})"
    application.execute(sql)
    with pytest.raises(RuntimeError, match=lost):
        revise(OTHER)
    assert application.execute("SELECT sql FROM sqlite_master WHERE name = 'thing'") == [(sql,)]


TYPE_MADE = {
    "boolean": ("value BOOLEAN, CHECK (value IN (0, 1))", "sa.BOOLEAN()", "sa.Integer()", "5"),
    "enum": (
        "value VARCHAR(1), CHECK (value IN ('a', 'b'))",
        "sa.Enum('a', 'b', create_constraint=True)",
        "sa.Text()",
        "'z'",
    ),
    "wider-enum": (
        "value VARCHAR(1), CHECK (value IN ('a', 'b'))",
        "sa.VARCHAR(1)",
        "sa.Enum('a', 'b', 'z', create_constraint=True)",
        "'z'",
    ),
}


@pytest.mark.parametrize("column, before, after, value", TYPE_MADE.values(), ids=TYPE_MADE)
def test_a_check_a_type_made_goes_with_the_type(application, revise, column, before, after, value):
    application.execute(f"CREATE TABLE thing (id INTEGER PRIMARY KEY, {column})")
    revise(f'    op.alter_column("thing", "value", existing_type={before}, type_={after})\n')
    application.execute(f"INSERT INTO thing (value) VALUES ({value})")


@pytest.mark.parametrize(
    "dependent",
    [
        "CREATE VIEW dependent AS SELECT other FROM thing",
        "CREATE TRIGGER dependent AFTER INSERT ON log BEGIN INSERT INTO thing (other) VALUES (1); END",
    ],
    ids=["view", "trigger"],
)
def test_a_rebuild_works_under_what_uses_the_table(application, revise, dependent):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, other INTEGER)")
    application.execute("CREATE TABLE log (id INTEGER PRIMARY KEY)")
    application.execute(dependent)
    revise(OTHER)
    assert application.execute("SELECT sql FROM sqlite_master WHERE name = 'dependent'") == [(dependent,)]


def test_a_dropped_column_that_a_view_uses_is_refused(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, other INTEGER)")
    application.execute("CREATE VIEW shown AS SELECT other FROM thing")
    with pytest.raises(RuntimeError, match="shown"):
        revise('    op.drop_column("thing", "other")\n')


def test_a_rename_reaches_another_tables_key_and_a_view(application, revise):
    application.execute("CREATE TABLE thing (id INTEGER PRIMARY KEY, code TEXT UNIQUE)")
    application.execute("CREATE TABLE child (code TEXT REFERENCES thing (code))")
    application.execute("CREATE VIEW shown AS SELECT code FROM thing")
    revise('    op.alter_column("thing", "code", new_column_name="name")\n')
    stored = dict(application.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    assert "name" in stored["child"] and "name" in stored["shown"]


@pytest.mark.parametrize("history", ["known", "unknown"])
def test_a_wider_integer_key_is_authored_once(application, tmp_path, history):
    application.author(sa.Column("other", sa.Integer))
    if history == "unknown":
        [first] = (tmp_path / "src" / PACKAGE / "migrations" / "versions" / PACKAGE).glob("0001*.py")
        first.write_text(
            first.read_text().replace(
                "def upgrade() -> None:\n",
                "def upgrade() -> None:\n"
                "    if op.get_context().dialect.name != 'sqlite':\n"
                "        raise RuntimeError('needs a database')\n",
                1,
            )
        )
        assert "needs a database" in first.read_text()
    application.migrate()
    metadata = lambda: sa.Table(  # noqa: E731
        "thing",
        sa.MetaData(),
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("other", sa.Integer),
    ).metadata
    assert "BigInteger" in application.author_from(metadata())
    application.migrate()
    application.execute("INSERT INTO thing (other) VALUES (1)")
    assert application.execute("SELECT id FROM thing") == [(1,)]
    assert "alter_column" not in application.author_from(metadata())


WITH_A_COLON = {
    "string-default": lambda: [sa.Column("value", sa.Text, server_default='{"a":1}')],
    "literal-default": lambda: [sa.Column("value", sa.Text, server_default=sa.literal('{"a":1}'))],
    "text-default": lambda: [sa.Column("value", sa.Text, server_default=sa.text("""'{"a"\\:1}'"""))],
    "check": lambda: [
        sa.Column("value", sa.Text),
        sa.CheckConstraint(sa.column("value") != '{"a":1}', name="named"),
    ],
    "predicate": lambda: [
        sa.Column("value", sa.Text),
        sa.Index("kept", "value", sqlite_where=sa.column("value") != '{"a":1}'),
    ],
    "computed": lambda: [
        sa.Column("value", sa.Text),
        sa.Column("marked", sa.Text, sa.Computed(sa.column("value") + '{"a":1}')),
    ],
}


@pytest.mark.parametrize("case", WITH_A_COLON)
def test_a_colon_in_sql_is_never_read_as_a_parameter(application, case):
    declared = WITH_A_COLON[case]
    def stored():
        rows = application.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")
        return any('{"a":1}' in sql for (sql,) in rows)

    application.author(*declared())
    application.migrate()
    assert stored()
    application.author(*declared(), sa.Column("note", sa.Integer))
    application.migrate()
    assert stored()
    application.author(*declared(), sa.Column("note", sa.Text))  # a rebuild
    application.migrate()
    assert stored()
    if case in ("check", "computed"):
        # Alembic compares no check, and would restore a computed column before its source.
        return
    application.author(sa.Column("note", sa.Text))
    application.migrate()
    application.migrate("downgrade", "0003")
    assert stored()
