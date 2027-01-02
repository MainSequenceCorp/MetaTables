"""Autogenerate never proposes dropping a table outside the provider's target (issue #125).

``other`` is a second namespace. In SQLite's one file its tables are ``other__<name>``.
"""

import importlib
import sys
from dataclasses import replace

import pytest
from alembic import command
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect
from typer.testing import CliRunner

from metatables.cli.app import app
from metatables.compiled_sql.sqlite import DRIVER
from metatables.migrations import alembic_config_for_provider
from metatables.migrations.scaffold import scaffold_migration_package

PACKAGE = "autogenerate_scope"
PROVIDER = f"{PACKAGE}.migrations:migration"
NO_MODELS = """
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
"""
MODEL_ON_ANOTHER_BASE = NO_MODELS + """
from sqlalchemy import Column, Integer

from metatables import PlatformManagedMetaTable


class OtherBase(DeclarativeBase):
    pass


class Item(PlatformManagedMetaTable, OtherBase):
    __tablename__ = "item"
    __metatable_identifier__ = "autogenerate_scope.item"
    __metatable_namespace__ = "autogenerate_scope"
    id = Column(Integer, primary_key=True)
"""


@pytest.fixture
def application(tmp_path, monkeypatch):
    """Scaffold an application with the CLI's defaults."""

    def scaffold(models=NO_MODELS, registered=None):
        root = scaffold_migration_package(
            code_repository_root=tmp_path,
            package=PACKAGE,
            module=f"{PACKAGE}.migrations",
            namespace=PACKAGE,
            metadata_ref=f"{PACKAGE}.models:Base.metadata",
        ).root
        (root.parent / "__init__.py").touch()
        (root.parent / "models.py").write_text(models)
        if registered:
            (root / "registry.py").write_text(
                f"from {PACKAGE}.models import {registered}\n"
                f"def metatable_provider_models():\n    return [{registered}]\n"
            )
        importlib.invalidate_caches()
        return importlib.import_module(f"{PACKAGE}.migrations").migration

    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    yield scaffold
    for module in list(sys.modules):
        if module.split(".")[0] == PACKAGE:
            sys.modules.pop(module)


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"{DRIVER}:///{tmp_path / 'shared.sqlite'}", namespaces=["other"])
    yield engine
    engine.dispose()


def target(*tables):
    metadata = MetaData()
    for name, schema, *extra in tables:
        Table(
            name,
            metadata,
            Column("id", Integer, primary_key=True),
            *(Column(column, String()) for column in extra),
            schema=schema,
        )
    return metadata


def upgrade_operations(provider, database, *existing):
    """Autogenerate through MetaTables' Alembic environment, in a file with ``existing`` tables."""
    with database.connect() as connection:
        for name in existing:
            name = name.removeprefix("main.").replace(".", "__")
            connection.exec_driver_sql(f"CREATE TABLE {name} (id INTEGER NOT NULL PRIMARY KEY)")
        connection.commit()
        config = alembic_config_for_provider(provider, sqlalchemy_url=str(database.url))
        config.attributes["connection"] = connection
        script = command.revision(config, message="change", autogenerate=True)
    with open(script.path) as revision:
        body = revision.read().split("def upgrade()")[1].split("def downgrade()")[0]
    return [line.strip() for line in body.splitlines() if "op." in line]


@pytest.mark.parametrize(
    "models, registered",
    [(NO_MODELS, None), (MODEL_ON_ANOTHER_BASE, "Item")],
    ids=["fresh-scaffold", "models-on-another-base"],
)
@pytest.mark.parametrize("explicit_url", [True, False], ids=["sqlalchemy-url", "api-connection"])
def test_revision_refuses_an_empty_target_before_it_touches_anything(
    application, database, tmp_path, monkeypatch, models, registered, explicit_url
):
    application(models, registered)
    with database.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE other_app__ledger (id INTEGER PRIMARY KEY)")
    monkeypatch.setattr(
        "metatables.cli.migrations._prepare_alembic_config",
        lambda *args, **kwargs: pytest.fail("Refuse before reserving anything in the catalog"),
    )
    arguments = ["migrations", "revision", "--provider", PROVIDER]
    if explicit_url:
        arguments += ["--sqlalchemy-url", str(database.url)]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 1
    assert "target_metadata holds no table" in result.output
    assert "--no-autogenerate" in result.output
    assert not list(tmp_path.glob("src/**/versions/*/[0-9]*.py"))


@pytest.mark.parametrize("existing", [(), ("other_app__ledger",)], ids=["empty", "shared"])
def test_environment_refuses_an_empty_target_without_the_cli(application, database, existing):
    with pytest.raises(RuntimeError, match="target_metadata holds no table"):
        upgrade_operations(application(), database, *existing)


def test_empty_target_still_authors_and_applies_a_drop_by_hand(application, database, tmp_path):
    provider = application()
    with database.begin() as connection:
        for name in ("retired", "other_app__ledger"):
            connection.exec_driver_sql(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
    result = CliRunner().invoke(
        app, ["migrations", "revision", "--provider", PROVIDER, "--no-autogenerate"]
    )
    assert result.exit_code == 0, result.output
    [revision] = tmp_path.glob("src/**/versions/*/0001_*.py")
    revision.write_text(revision.read_text().replace("    pass", "    op.drop_table('retired')", 1))
    command.upgrade(alembic_config_for_provider(provider, sqlalchemy_url=str(database.url)), "head")
    tables = set(inspect(database).get_table_names())
    assert "retired" not in tables and "other_app__ledger" in tables


@pytest.mark.parametrize("schema", [None, "main", "other"], ids=["unset", "default", "named"])
def test_same_named_table_in_another_schema_is_not_dropped(application, database, schema):
    provider = replace(application(), target_metadata=target(("asset", schema, "note")))
    operations = "\n".join(
        upgrade_operations(
            provider, database, "main.asset", "other.asset", "main.ledger", "other.ledger"
        )
    )
    assert "drop_table" not in operations
    # The provider's own table is still compared, not proposed as a new one.
    assert "add_column" in operations and "create_table" not in operations
    assert ("schema='other'" in operations) is (schema == "other")


@pytest.mark.parametrize(
    "schema, existing", [(None, "other.asset"), ("main", "other.asset"), ("other", "main.asset")]
)
def test_missing_table_is_created_and_its_namesake_kept(application, database, schema, existing):
    provider = replace(application(), target_metadata=target(("asset", schema)))
    operations = "\n".join(upgrade_operations(provider, database, existing))
    assert "create_table" in operations and "drop_table" not in operations


def test_same_name_in_two_schemas_of_the_target_is_compared_in_both(application, database):
    provider = replace(
        application(),
        target_metadata=target(("asset", None, "note"), ("asset", "other", "note")),
    )
    operations = "\n".join(upgrade_operations(provider, database, "main.asset", "other.asset"))
    assert operations.count("add_column") == 2
    assert "create_table" not in operations and "drop_table" not in operations


def test_object_hook_cannot_widen_the_scope(application, database):
    provider = replace(
        application(),
        target_metadata=target(("asset", "other")),
        include_object_hook=lambda *_: True,
    )
    assert not upgrade_operations(provider, database, "main.asset", "other.asset")


def test_object_hook_cannot_stand_in_for_a_target(application, database):
    provider = replace(application(), include_object_hook=lambda *_: True)
    with pytest.raises(RuntimeError, match="target_metadata holds no table"):
        upgrade_operations(provider, database, "main.ledger")


def test_name_hook_still_owns_the_scope_it_declares(application, database):
    provider = replace(
        application(),
        include_name_hook=lambda name, kind, _parents: kind != "table" or name == "retired",
    )
    existing = (f"{PACKAGE}.retired", f"{PACKAGE}.ledger", "main.retired", "other.retired")
    assert upgrade_operations(provider, database, *existing) == [
        f"op.drop_table('retired', schema='{PACKAGE}')"
    ]
    assert inspect(database).has_table("retired", schema=PACKAGE)  # authoring changes no table
