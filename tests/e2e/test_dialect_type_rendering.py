"""A revision authored on SQLite renders PostgreSQL types as PostgreSQL would (issue #129)."""

import importlib
import io
import sys
from dataclasses import replace

import pytest
from alembic import command
from alembic.autogenerate import render_python_code
from alembic.migration import MigrationContext
from alembic.operations import ops
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, Text, create_engine, inspect
from sqlalchemy.dialects import postgresql

from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package
from metatables.models.encryption import EncryptedString

PACKAGE = "type_rendering"
JSONB = postgresql.JSONB
ON_SQLITE = {
    "jsonb": JSONB(),
    "jsonb-none-as-null": JSONB(none_as_null=True),
    "jsonb-subtype": JSONB(astext_type=String(40)),
    "json": postgresql.JSON(),
    "jsonb-as-variant": JSON().with_variant(JSONB(), "postgresql"),
    "jsonb-with-variant": JSONB().with_variant(JSON(), "sqlite"),
}
HOSTED_ONLY = {
    "hstore": postgresql.HSTORE(),
    "array": postgresql.ARRAY(String(20)),
    "array-of-jsonb": postgresql.ARRAY(JSONB()),
    "array-of-encrypted": postgresql.ARRAY(EncryptedString(secret="UNUSED")),
    "array-with-variant": postgresql.ARRAY(Text()).with_variant(JSON(), "sqlite"),
}


@pytest.fixture
def application(tmp_path, monkeypatch):
    """Autogenerate on SQLite a table with a column of the given type."""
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
    url = f"sqlite:///{tmp_path / 'authoring.sqlite'}"

    def author(column_type):
        metadata = MetaData()
        table = Table(
            "payload", metadata, Column("id", Integer, primary_key=True), Column("value", column_type)
        )
        target = replace(provider, target_metadata=metadata)
        config = alembic_config_for_provider(target, sqlalchemy_url=url)
        script = command.revision(config, message="payload", autogenerate=True)
        with open(script.path) as revision:
            return target, table, revision.read()

    yield author
    for module in list(sys.modules):
        if module.split(".")[0] == PACKAGE:
            sys.modules.pop(module)


def rendered_on_postgresql(table):
    """Alembic's own rendering with its PostgreSQL implementation; no database is needed."""

    def encrypted_as_text(kind, item, _context):
        return "sa.Text()" if kind == "type" and isinstance(item, EncryptedString) else False

    return render_python_code(
        ops.UpgradeOps([ops.CreateTableOp.from_table(table)]),
        render_item=encrypted_as_text,
        migration_context=MigrationContext.configure(dialect_name="postgresql"),
    )


def value_column(code):
    [line] = [line.strip() for line in code.splitlines() if "sa.Column('value'" in line]
    return line


def apply_on_postgresql(provider):
    """Run the revision against PostgreSQL's dialect, printing its SQL instead of executing it."""
    sql = io.StringIO()
    config = alembic_config_for_provider(
        provider, sqlalchemy_url="postgresql://", output_buffer=sql
    )
    command.upgrade(config, "head", sql=True)
    return sql.getvalue()


@pytest.mark.parametrize("column_type", ON_SQLITE.values(), ids=ON_SQLITE)
def test_type_authored_on_sqlite_applies_on_both(application, tmp_path, column_type):
    provider, table, revision = application(column_type)
    assert value_column(revision) == value_column(rendered_on_postgresql(table))
    assert "from sqlalchemy.dialects import postgresql" in revision
    kind = column_type.compile(dialect=postgresql.dialect())
    assert f"value {kind}" in apply_on_postgresql(provider)
    url = f"sqlite:///{tmp_path / 'applied.sqlite'}"
    command.upgrade(alembic_config_for_provider(provider, sqlalchemy_url=url), "head")
    engine = create_engine(url)
    assert [c["name"] for c in inspect(engine).get_columns("payload")] == ["id", "value"]
    engine.dispose()


@pytest.mark.parametrize("column_type", HOSTED_ONLY.values(), ids=HOSTED_ONLY)
def test_hosted_only_type_authored_on_sqlite_applies_offline(application, column_type):
    provider, table, revision = application(column_type)
    assert value_column(revision) == value_column(rendered_on_postgresql(table))
    assert "from sqlalchemy.dialects import postgresql" in revision
    assert "value " in apply_on_postgresql(provider)
