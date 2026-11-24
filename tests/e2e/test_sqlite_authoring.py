"""A revision authored on SQLite is the one PostgreSQL needs, in both directions (issue #135).

No server is used: Alembic prints the SQL it would send to PostgreSQL. Each revision is
also applied to SQLite, upgrade and downgrade, where the local runtime runs it.
"""

import importlib
import io
import re
import sys
import warnings
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.operations import ops
from sqlalchemy.dialects import postgresql

from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package
from metatables.models.encryption import EncryptedString

PACKAGE = "sqlite_authoring"
JSONB = postgresql.JSONB
PG = postgresql.dialect()

TYPES = {
    "integer": sa.Integer(),
    "bigint": sa.BigInteger(),
    "smallint": sa.SmallInteger(),
    "boolean": sa.Boolean(),
    "string": sa.String(40),
    "text": sa.Text(),
    "char": sa.CHAR(3),
    "float": sa.Float(),
    "float-53": sa.Float(53),
    "double": sa.Double(),
    "double-precision": postgresql.DOUBLE_PRECISION(),
    "real": sa.REAL(),
    "numeric": sa.Numeric(18, 6),
    "date": sa.Date(),
    "datetime": sa.DateTime(),
    "datetime-tz": sa.DateTime(timezone=True),
    "timestamp-tz": sa.TIMESTAMP(timezone=True),
    "timestamp-tz-precision": postgresql.TIMESTAMP(timezone=True, precision=3),
    "time": sa.Time(),
    "time-tz": sa.Time(timezone=True),
    "interval": sa.Interval(),
    "binary": sa.LargeBinary(),
    "uuid": sa.Uuid(),
    "uuid-as-string": sa.Uuid(as_uuid=False),
    "generic-uuid": sa.UUID(),
    "dialect-uuid": postgresql.UUID(),
    "json": sa.JSON(),
    "dialect-json": postgresql.JSON(),
    "jsonb": JSONB(),
    "jsonb-as-variant": sa.JSON().with_variant(JSONB(), "postgresql"),
    "jsonb-with-variant": JSONB().with_variant(sa.JSON(), "sqlite"),
    "bytea-with-variant": postgresql.BYTEA().with_variant(sa.LargeBinary(), "sqlite"),
    "inet-with-variant": postgresql.INET().with_variant(sa.String(45), "sqlite"),
    "array-with-variant": postgresql.ARRAY(sa.Text()).with_variant(sa.JSON(), "sqlite"),
    "enum": sa.Enum("a", "b", name="kind"),
    "enum-as-text": sa.Enum("a", "b", native_enum=False),
    "bigint-with-variant": sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
    "encrypted": EncryptedString(secret="UNUSED"),
}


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
        count = 0

        def config(self, url=None, target=None, output=None):
            return alembic_config_for_provider(
                replace(provider, target_metadata=target) if target is not None else provider,
                sqlalchemy_url=url or str(engine.url),
                stdout=io.StringIO(),
                output_buffer=output,
            )

        def author(self, *items):
            metadata = sa.MetaData()
            sa.Table("thing", metadata, sa.Column("id", sa.Integer, primary_key=True), *items)
            self.count += 1
            script = command.revision(
                self.config(target=metadata), autogenerate=True, rev_id=f"{self.count:04d}"
            )
            self.path = Path(script.path)
            return self.body("upgrade")

        def body(self, direction):
            text = self.path.read_text().split(f"def {direction}()")[1]
            return text.split("# ### commands auto generated")[1].split("# ### end Alembic")[0]

        def write(self, upgrade, downgrade="    pass\n"):
            """A revision written by hand."""
            self.count += 1
            previous = repr(f"{self.count - 1:04d}") if self.count > 1 else None
            folder = root / "versions" / PACKAGE
            self.path = folder / f"{self.count:04d}_by_hand.py"
            self.path.write_text(
                "import sqlalchemy as sa\nfrom alembic import op\n"
                "from sqlalchemy.dialects import postgresql\n\n"
                f'revision = "{self.count:04d}"\ndown_revision = {previous}\n'
                "branch_labels = depends_on = None\n\n"
                f"def upgrade():\n{upgrade}\n\ndef downgrade():\n{downgrade}"
            )

        def apply(self, operation="upgrade", revision="head"):
            getattr(command, operation)(self.config(), revision)

        def on_postgresql(self, operation="upgrade"):
            """The SQL the last revision sends to PostgreSQL."""
            before = f"{self.count - 1:04d}" if self.count > 1 else "base"
            last = f"{self.count:04d}"
            span = f"{before}:{last}" if operation == "upgrade" else f"{last}:{before}"
            output = io.StringIO()
            getattr(command, operation)(
                self.config(url="postgresql://", output=output), span, sql=True
            )
            return " ".join(output.getvalue().split())

        def schema(self):
            with engine.connect() as connection:
                columns = connection.exec_driver_sql("PRAGMA table_info(thing)").all()
                indexes = connection.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
                ).all()
            return {row[1]: (str(row[2]).upper(), row[4]) for row in columns}, dict(indexes)

        def execute(self, sql):
            with engine.begin() as connection:
                connection.exec_driver_sql(sql)

        def rows(self, sql):
            with engine.connect() as connection:
                return connection.exec_driver_sql(sql).all()

    yield Application()
    engine.dispose()
    for module in list(sys.modules):
        if module.split(".")[0] == PACKAGE:
            sys.modules.pop(module)


@pytest.mark.parametrize("kind", TYPES.values(), ids=TYPES)
def test_dropping_a_column_restores_its_declared_type(application, kind):
    application.author(sa.Column("value", kind))
    application.apply()
    before = application.schema()
    application.author()
    downgrade = application.on_postgresql("downgrade")
    assert f"ADD COLUMN value {kind.compile(dialect=PG)};" in downgrade
    application.apply()
    application.apply("downgrade", "0001")
    assert application.schema() == before


@pytest.mark.parametrize("kind", TYPES.values(), ids=TYPES)
def test_changing_a_type_restores_the_declared_one(application, kind):
    application.author(sa.Column("value", kind))
    application.apply()
    before = application.schema()
    other = sa.Text() if isinstance(kind, sa.Integer) else sa.Integer()
    application.author(sa.Column("value", other))
    downgrade = application.on_postgresql("downgrade")
    assert f"ALTER COLUMN value TYPE {kind.compile(dialect=PG)}" in downgrade
    application.apply()
    application.apply("downgrade", "0001")
    assert application.schema() == before


@pytest.mark.parametrize("kind", TYPES.values(), ids=TYPES)
def test_an_unchanged_column_is_never_changed_again(application, kind):
    application.author(sa.Column("value", kind))
    application.apply()
    assert "op." not in application.author(sa.Column("value", kind))


INVISIBLE_CHANGES = {
    "json-to-jsonb": (sa.JSON(), JSONB()),
    "jsonb-to-json": (JSONB(), sa.JSON()),
    "timezone-added": (sa.DateTime(), sa.DateTime(timezone=True)),
    "timezone-removed": (sa.TIMESTAMP(timezone=True), sa.TIMESTAMP()),
    "time-timezone": (sa.Time(), sa.Time(timezone=True)),
    "uuid-from-char": (sa.CHAR(32), sa.Uuid()),
    "bigint-from-integer": (
        sa.Integer(),
        sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
    ),
}


@pytest.mark.parametrize("before, after", INVISIBLE_CHANGES.values(), ids=INVISIBLE_CHANGES)
def test_a_change_sqlite_cannot_show_is_still_authored(application, before, after):
    application.author(sa.Column("value", before))
    application.apply()
    application.author(sa.Column("value", after))
    assert f"TYPE {after.compile(dialect=PG)}" in application.on_postgresql()
    assert f"TYPE {before.compile(dialect=PG)}" in application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0001")


DEFAULTS = {
    "false": (sa.Boolean(), sa.false(), "false"),
    "true": (sa.Boolean(), sa.true(), "true"),
    "now": (sa.DateTime(timezone=True), sa.func.now(), "now()"),
    "today": (sa.Date(), sa.func.current_date(), "(CURRENT_DATE)"),
    "function": (sa.Float(), sa.func.random(), "(random())"),
    "cast": (JSONB(), sa.cast(sa.literal_column("'{}'"), JSONB), "CAST('{}' AS JSONB)"),
    "quoted-string": (sa.String(10), "new", "'new'"),
    "time-of-day": (sa.String(10), sa.text("'12:30'"), "'12:30'"),
    "number": (sa.Integer(), sa.text("0"), "0"),
}


@pytest.mark.parametrize("kind, default, expected", DEFAULTS.values(), ids=DEFAULTS)
def test_a_server_default_is_hosted_sql_in_both_directions(application, kind, default, expected):
    column = lambda: sa.Column("value", kind, server_default=default)  # noqa: E731
    application.author(column())
    assert f"DEFAULT {expected}" in application.on_postgresql()
    application.apply()
    before = application.schema()
    assert "op." not in application.author(column())
    application.apply()
    application.author()
    assert f"DEFAULT {expected}" in application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0002")
    assert application.schema() == before


def test_changing_a_server_default_restores_the_declared_one(application):
    application.author(sa.Column("value", sa.Boolean(), server_default=sa.false()))
    application.apply()
    application.author(sa.Column("value", sa.Boolean(), server_default=sa.true()))
    assert "SET DEFAULT true" in application.on_postgresql()
    assert "SET DEFAULT false" in application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0001")
    assert application.schema()[0]["value"] == ("BOOLEAN", "0")


PREDICATES = {
    "is-true": (lambda t: t.c.flag.is_(True), "flag IS true"),
    "equals-true": (lambda t: t.c.flag == sa.true(), "flag = true"),
    "negated": (lambda t: ~t.c.flag, "NOT flag"),
    "distinct": (lambda t: t.c.number.is_distinct_from(1), "number IS DISTINCT FROM 1"),
    "ilike": (lambda t: t.c.name.ilike("a%"), "name ILIKE 'a%'"),
    "is-null": (lambda t: t.c.name.is_(None), "name IS NULL"),
}


def predicate_columns():
    return (
        sa.Column("flag", sa.Boolean),
        sa.Column("name", sa.String(20)),
        sa.Column("number", sa.Integer),
    )


@pytest.mark.parametrize("condition, expected", PREDICATES.values(), ids=PREDICATES)
def test_a_partial_index_is_hosted_sql_in_both_directions(application, condition, expected):
    def items():
        table = sa.Table("thing", sa.MetaData(), *predicate_columns())
        where = condition(table)
        return (
            *predicate_columns(),
            sa.Index("thing_partial", "number", unique=True, postgresql_where=where),
        )

    application.author(*items())
    # ``%`` is doubled for the driver when the SQL is only printed.
    upgrade = application.on_postgresql().replace("%%", "%")
    assert f"CREATE UNIQUE INDEX thing_partial ON thing (number) WHERE {expected};" in upgrade
    application.apply()
    before = application.schema()
    application.author(*predicate_columns())
    downgrade = application.on_postgresql("downgrade").replace("%%", "%")
    assert f"CREATE UNIQUE INDEX thing_partial ON thing (number) WHERE {expected};" in downgrade
    application.apply()
    application.apply("downgrade", "0001")
    assert application.schema() == before


@pytest.mark.parametrize(
    "condition, expected",
    [PREDICATES["is-true"], PREDICATES["negated"], PREDICATES["distinct"]],
    ids=["is-true", "negated", "distinct"],
)
def test_a_check_constraint_is_hosted_sql(application, condition, expected):
    table = sa.Table("thing", sa.MetaData(), *predicate_columns())
    check = sa.CheckConstraint(str(expected), name="thing_check")
    check.sqltext = condition(table)
    application.author(*predicate_columns(), check)
    assert f"CHECK ({expected})" in application.on_postgresql()
    application.apply()


def test_an_index_keeps_its_method_included_columns_and_order(application):
    columns = lambda: (sa.Column("a", sa.Integer), sa.Column("b", sa.Integer))  # noqa: E731
    application.author(
        *columns(),
        sa.Index("thing_brin", "a", postgresql_using="brin"),
        sa.Index("thing_covering", "b", postgresql_include=["a"]),
    )
    application.apply()
    application.write('    op.create_index("thing_desc", "thing", [sa.text("a DESC")])\n')
    application.apply()
    application.author(*columns())
    downgrade = application.on_postgresql("downgrade")
    assert "CREATE INDEX thing_brin ON thing USING brin (a);" in downgrade
    assert "CREATE INDEX thing_covering ON thing (b) INCLUDE (a);" in downgrade
    assert "CREATE INDEX thing_desc ON thing (a DESC);" in downgrade


def test_a_unique_constraint_keeps_its_options(application):
    column = lambda: sa.Column("value", sa.Integer)  # noqa: E731
    application.author(
        column(),
        sa.UniqueConstraint("value", name="thing_value", postgresql_nulls_not_distinct=True),
    )
    application.apply()
    application.author(column())
    assert "UNIQUE NULLS NOT DISTINCT (value)" in application.on_postgresql("downgrade")


@pytest.mark.parametrize("options", [{}, {"always": True, "start": 5}], ids=["default", "always"])
def test_an_identity_is_stable_and_restored(application, options):
    column = lambda: sa.Column("value", sa.Integer, sa.Identity(**options), nullable=False)  # noqa: E731
    application.author(column())
    application.apply()
    assert "op." not in application.author(column())
    application.apply()
    application.author()
    kind = "ALWAYS" if options else "BY DEFAULT"
    assert f"ADD COLUMN value INTEGER GENERATED {kind} AS IDENTITY" in application.on_postgresql(
        "downgrade"
    )


def test_a_dropped_column_keeps_its_comment_and_computed_storage(application):
    application.author(
        sa.Column("noted", sa.Integer, comment="why it is here"),
        sa.Column("next_id", sa.Integer, sa.Computed("id + 1", persisted=True)),
    )
    application.apply()
    application.author()
    downgrade = application.on_postgresql("downgrade")
    assert "IS 'why it is here'" in downgrade
    assert "next_id INTEGER GENERATED ALWAYS AS (id + 1) STORED" in downgrade


CREATE_THING = """    op.create_table("thing", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("doc", postgresql.JSONB()))
"""


@pytest.mark.parametrize(
    "later, column, expected",
    [
        ('    op.alter_column("thing", "doc", new_column_name="payload")\n', "payload", "JSONB"),
        (
            '    with op.batch_alter_table("thing") as batch_op:\n'
            '        batch_op.add_column(sa.Column("extra", postgresql.TIMESTAMP(timezone=True)))\n',
            "extra",
            "TIMESTAMP WITH TIME ZONE",
        ),
        (
            '    for name in ("first", "second"):\n'
            '        op.add_column("thing", sa.Column(name, postgresql.JSONB()))\n',
            "second",
            "JSONB",
        ),
        (
            '    if op.get_bind().dialect.name == "sqlite":\n'
            '        op.add_column("thing", sa.Column("address", sa.String(45)))\n'
            "    else:\n"
            '        op.add_column("thing", sa.Column("address", postgresql.INET()))\n',
            "address",
            "INET",
        ),
        (
            '    op.execute("UPDATE thing SET doc = NULL")\n'
            "    op.get_bind().execute(sa.text(\"DELETE FROM thing WHERE id < 0\"))\n",
            "doc",
            "JSONB",
        ),
    ],
    ids=["renamed", "batch", "loop", "dialect-branch", "data-statements"],
)
def test_the_history_follows_hand_written_revisions(application, later, column, expected):
    application.write(CREATE_THING)
    application.write(later)
    application.apply()
    application.author()
    assert f"ADD COLUMN {column} {expected};" in application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0002")
    assert column in application.schema()[0]


UNREADABLE = {
    "raw-ddl": (
        '    if op.get_bind().dialect.name != "sqlite":\n'
        '        op.execute("ALTER TABLE thing ALTER COLUMN doc TYPE json")\n'
    ),
    "dynamic-sql": (
        '    if op.get_bind().dialect.name != "sqlite":\n'
        "        op.execute(\"DO $$ BEGIN EXECUTE 'anything'; END $$\")\n"
    ),
    "reads-the-database": (
        '    op.get_bind().execute(sa.text("SELECT count(*) FROM thing")).scalar()\n'
    ),
}


@pytest.mark.parametrize("later", UNREADABLE.values(), ids=UNREADABLE)
def test_a_type_nobody_can_know_is_refused_never_guessed(application, later):
    application.write(CREATE_THING)
    application.write(later)
    application.apply()
    with pytest.warns(UserWarning, match=r"thing\.doc"):
        application.author()
    # The upgrade is still authored, and the downgrade still runs where the types are SQLite's.
    assert "DROP COLUMN doc" in application.on_postgresql()
    with pytest.raises(NotImplementedError, match=r"thing\.doc"):
        application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0002")
    assert "doc" in application.schema()[0]


def test_a_column_no_revision_declares_is_refused(application):
    application.author()
    application.apply()
    application.execute("ALTER TABLE thing ADD COLUMN stray TEXT")
    with pytest.warns(UserWarning, match=r"thing\.stray"):
        application.author()
    with pytest.raises(NotImplementedError, match=r"thing\.stray"):
        application.on_postgresql("downgrade")


def test_replaying_the_history_does_not_touch_the_database(application):
    application.write(
        CREATE_THING + '    op.execute("INSERT INTO thing (id) VALUES (1)")\n'
    )
    application.apply()
    application.execute("UPDATE thing SET id = 7")
    application.author()  # would insert id 1 again if the replay reached the database
    application.execute("INSERT INTO thing (id) VALUES (1)")


def test_a_generated_revision_is_plain_python_that_imports_what_it_uses(application):
    application.author(
        sa.Column("doc", JSONB()),
        sa.Column("flag", sa.Boolean(), server_default=sa.false()),
    )
    text = application.path.read_text()
    compile(text, str(application.path), "exec")
    assert "from metatables" not in text
    assert re.search(r"server_default=sa\.text\('0' if op\.get_context\(\)\.dialect\.name", text)


def test_authoring_warns_about_nothing_it_knows(application):
    application.author(sa.Column("doc", JSONB()), sa.Column("at", sa.DateTime(timezone=True)))
    application.apply()
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        application.author()


@pytest.mark.parametrize(
    "write",
    [
        'context.execute("INSERT INTO ledger VALUES (1)")',
        'context.get_bind().execute(sa.text("INSERT INTO ledger VALUES (1)"))',
        'context.get_context().execute("INSERT INTO ledger VALUES (1)")',
        "SAVED[0].exec_driver_sql('INSERT INTO ledger VALUES (1)') if SAVED else None",
    ],
    ids=["context-execute", "context-bind", "context-context", "a-connection-it-kept"],
)
def test_the_replay_cannot_write_by_any_route(application, write):
    application.write(
        CREATE_THING
        + '    op.create_table("ledger", sa.Column("id", sa.Integer()))\n'
        + f"    {write}\n"
    )
    text = application.path.read_text().replace(
        "from alembic import op\n",
        "from alembic import context, op\nimport builtins\n"
        'SAVED = getattr(builtins, "_authoring_probe", [])\n',
    )
    application.path.write_text(text)
    application.apply()
    application.execute("DELETE FROM ledger")
    if "SAVED" in write:
        import builtins
        from unittest import mock

        from sqlalchemy.engine import Connection

        kept = []
        begin = Connection.__enter__

        def keep(connection):
            kept.append(connection)
            return begin(connection)

        with mock.patch.object(builtins, "_authoring_probe", kept, create=True), mock.patch.object(
            Connection, "__enter__", keep
        ), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            application.author()
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            application.author()
    assert application.rows("SELECT * FROM ledger") == []


def test_a_type_that_cannot_be_compared_is_said_out_loud(application):
    application.write(CREATE_THING)
    application.write(UNREADABLE["reads-the-database"])
    application.apply()
    with pytest.warns(UserWarning, match=r"cannot compare.*thing\.doc"):
        application.author(sa.Column("doc", JSONB()))


def test_a_type_both_dialects_share_needs_no_warning(application):
    application.author()
    application.apply()
    application.execute("ALTER TABLE thing ADD COLUMN note TEXT")
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        application.author(sa.Column("note", sa.Text()))


def test_an_index_follows_a_renamed_column(application):
    application.write(CREATE_THING + '    op.create_index("thing_doc", "thing", ["doc"])\n')
    application.write('    op.alter_column("thing", "doc", new_column_name="payload")\n')
    application.apply()
    application.author(sa.Column("payload", JSONB()))
    assert "CREATE INDEX thing_doc ON thing (payload);" in application.on_postgresql("downgrade")


def test_a_renamed_column_inside_an_index_option_is_refused(application):
    application.write(
        CREATE_THING
        + '    op.create_index("thing_doc", "thing", ["id"], postgresql_include=["doc"])\n'
    )
    application.write('    op.alter_column("thing", "doc", new_column_name="payload")\n')
    application.apply()
    with pytest.warns(UserWarning, match="index thing_doc"):
        application.author(sa.Column("payload", JSONB()))


def test_creating_only_if_absent_does_not_replace_what_exists(application):
    application.write(CREATE_THING + '    op.create_index("thing_id", "thing", ["id"], unique=True)\n')
    application.write(
        '    op.create_table("thing", sa.Column("id", sa.Integer()), sa.Column("doc", sa.JSON()),\n'
        "                    if_not_exists=True)\n"
        '    op.create_index("thing_id", "thing", ["id"], if_not_exists=True)\n'
    )
    application.apply()
    application.author()
    downgrade = application.on_postgresql("downgrade")
    assert "ADD COLUMN doc JSONB;" in downgrade
    assert "CREATE UNIQUE INDEX thing_id ON thing (id);" in downgrade


def test_an_escaped_string_does_not_hide_the_statement_after_it(application):
    application.write(CREATE_THING)
    application.write(
        '    if op.get_bind().dialect.name != "sqlite":\n'
        '        op.execute("SELECT E\'it\\\\\'s\'; ALTER TABLE thing ALTER COLUMN doc TYPE json; SELECT \'x\'")\n'
    )
    application.apply()
    with pytest.warns(UserWarning, match=r"thing\.doc"):
        application.author()


def test_the_authoring_dialect_does_not_change_the_revision():
    from alembic.autogenerate import render_python_code
    from alembic.migration import MigrationContext

    from metatables.migrations.authoring import render_for_both_dialects

    def rendered(dialect):
        table = sa.Table(
            "thing",
            sa.MetaData(),
            sa.Column("flag", sa.Boolean(), server_default=sa.false()),
            sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("name", sa.String(20)),
        )
        table.append_constraint(sa.CheckConstraint(table.c.name.ilike("a%"), name="thing_name"))
        index = sa.Index("thing_flag", table.c.name, postgresql_where=table.c.flag.is_(True))
        cast = sa.Index("thing_cast", sa.cast(table.c.flag, sa.Double))
        context = MigrationContext.configure(dialect_name=dialect)
        render_for_both_dialects(context)
        created = [ops.CreateTableOp.from_table(table)]
        created += [ops.CreateIndexOp.from_index(item) for item in (index, cast)]
        return render_python_code(ops.UpgradeOps(created), migration_context=context)

    assert rendered("sqlite") == rendered("postgresql")


def test_an_expression_index_is_hosted_sql_and_applies_on_sqlite(application):
    table = sa.Table("thing", sa.MetaData(), sa.Column("number", sa.Integer))
    expression = sa.cast(table.c.number, sa.Double)
    application.author(sa.Column("number", sa.Integer), sa.Index("thing_cast", sa.text("number")))
    application.write(
        "    op.create_index('thing_double', 'thing', [sa.literal_column("
        "'CAST(number AS DOUBLE)' if op.get_context().dialect.name == 'sqlite' "
        "else 'CAST(number AS DOUBLE PRECISION)')])\n"
    )
    expected = str(expression.compile(dialect=PG)).replace("thing.", "")
    assert expected in application.on_postgresql()
    application.apply()


def test_an_expression_index_in_the_model_is_authored_once(application):
    def bound_items():
        name = sa.Column("name", sa.String(20))
        return name, sa.Index("thing_lower_name", sa.func.lower(name), unique=True)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        application.author(sa.Column("name", sa.String(20)))
        application.apply()
        application.author(*bound_items())
        assert "CREATE UNIQUE INDEX thing_lower_name ON thing (" in application.on_postgresql()
        application.apply()
        assert "thing_lower_name" in application.schema()[1]
        assert "op." not in application.author(*bound_items())


def test_an_expression_index_of_a_new_table_is_authored(application):
    name = sa.Column("name", sa.String(20))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        application.author(name, sa.Index("thing_lower_name", sa.func.lower(name), unique=True))
    assert "CREATE UNIQUE INDEX thing_lower_name ON thing (" in application.on_postgresql()


def number(*constraints, **options):
    return sa.Column("value", sa.Integer, *constraints, **options)


REFERENCE = "FOREIGN KEY(value) REFERENCES thing (id)"
CONSTRAINT_CHANGES = {
    "column-with-a-key-added": (
        lambda: [],
        lambda: [number(sa.ForeignKey("thing.id"))],
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE}",
        "DROP COLUMN value",  # which takes the key with it
    ),
    "key-added": (
        lambda: [number()],
        lambda: [number(sa.ForeignKey("thing.id"))],
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE}",
        "DROP CONSTRAINT thing_value_fkey",
    ),
    "key-removed": (
        lambda: [number(sa.ForeignKey("thing.id"))],
        lambda: [number()],
        "DROP CONSTRAINT thing_value_fkey",
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE}",
    ),
    "key-changed": (
        lambda: [number(sa.ForeignKey("thing.id"))],
        lambda: [number(sa.ForeignKey("thing.id", ondelete="CASCADE"))],
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE} ON DELETE CASCADE",
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE}",
    ),
    "column-with-a-key-dropped": (
        lambda: [number(sa.ForeignKey("thing.id"))],
        lambda: [],
        "DROP COLUMN value",
        f"ADD CONSTRAINT thing_value_fkey {REFERENCE}",
    ),
    "unique-added": (
        lambda: [number()],
        lambda: [number(unique=True)],
        "ADD CONSTRAINT thing_value_key UNIQUE (value)",
        "DROP CONSTRAINT thing_value_key",
    ),
    "unique-removed": (
        lambda: [number(unique=True)],
        lambda: [number()],
        "DROP CONSTRAINT thing_value_key",
        "ADD CONSTRAINT thing_value_key UNIQUE (value)",
    ),
}


@pytest.mark.parametrize(
    "before, after, upgrade, downgrade", CONSTRAINT_CHANGES.values(), ids=CONSTRAINT_CHANGES
)
def test_an_unnamed_constraint_has_its_hosted_name(application, before, after, upgrade, downgrade):
    application.author(*before())
    application.apply()
    application.author(*after())
    assert upgrade in application.on_postgresql()
    assert downgrade in application.on_postgresql("downgrade")
    application.apply()
    application.apply("downgrade", "0001")
    application.apply()
    assert "op." not in application.author(*after())


DEPENDENTS = {
    "check": lambda: [sa.CheckConstraint("value >= 0", name="thing_check")],
    "check-with-a-kept-column": lambda: [sa.CheckConstraint("value >= other", name="thing_check")],
    "predicate": lambda: [sa.Index("thing_other", "other", postgresql_where=sa.text("value > 0"))],
}


@pytest.mark.parametrize("dependents", DEPENDENTS.values(), ids=DEPENDENTS)
def test_what_uses_a_dropped_column_goes_with_it(application, dependents):
    application.author(number(), sa.Column("other", sa.Integer), *dependents())
    application.apply()
    application.write('    op.drop_column("thing", "value")\n')
    application.apply()
    assert "value" not in application.schema()[0]
    assert "thing_other" not in application.schema()[1]


def test_a_constraint_written_unnamed_is_named_when_sqlite_applies_it(application):
    application.write(CREATE_THING + '    op.add_column("thing", sa.Column("value", sa.Integer()))\n')
    application.write('    op.create_foreign_key(None, "thing", "thing", ["value"], ["id"])\n')
    application.apply()
    [(sql,)] = application.rows("SELECT sql FROM sqlite_master WHERE name = 'thing'")
    assert "thing_value_fkey" in sql


@pytest.mark.parametrize(
    "table, columns, suffix, expected",
    [
        ("thing", ["value"], "fkey", "thing_value_fkey"),
        ("thing", ["a", "b"], "key", "thing_a_b_key"),
        ("t" * 70, ["value"], "fkey", "t" * 52 + "_value_fkey"),
        ("t" * 70, ["c" * 70], "fkey", "t" * 29 + "_" + "c" * 28 + "_fkey"),
    ],
)
def test_the_default_name_is_truncated_as_hosted(table, columns, suffix, expected):
    from metatables.contracts.constraint_names import postgresql_constraint_name

    assert len(expected) == 63 or len(table) < 63
    assert postgresql_constraint_name(table, columns, suffix) == expected


def test_a_second_key_on_a_column_is_never_given_the_firsts_name(application):
    application.write(
        '    op.create_table("one", sa.Column("id", sa.Integer(), primary_key=True))\n'
        '    op.create_table("two", sa.Column("id", sa.Integer(), primary_key=True))\n'
        '    op.create_table("thing", sa.Column("id", sa.Integer(), primary_key=True),\n'
        '                    sa.Column("value", sa.Integer(), sa.ForeignKey("one.id")))\n'
    )
    application.apply()
    metadata = sa.MetaData()
    for name in ("one", "two"):
        sa.Table(name, metadata, sa.Column("id", sa.Integer, primary_key=True))
    sa.Table(
        "thing",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("value", sa.Integer, sa.ForeignKey("one.id"), sa.ForeignKey("two.id")),
    )
    application.count += 1
    with pytest.warns(UserWarning, match="More than one constraint of thing"):
        script = command.revision(
            application.config(target=metadata), autogenerate=True, rev_id="0002"
        )
    application.path = Path(script.path)
    upgrade = application.body("upgrade")
    assert "create_foreign_key(None" in upgrade
    application.apply()
    rows = application.rows("SELECT \"table\" FROM pragma_foreign_key_list('thing')")
    assert sorted(row[0] for row in rows) == ["one", "two"]
