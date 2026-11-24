"""A revision's baseline is what is applied, not what it is about to create (issue #127)."""

import importlib
from uuid import UUID

import pytest
from sqlalchemy import create_engine
from typer.testing import CliRunner

from metatables import MetaTable
from metatables.cli.app import app
from metatables.client.runtime_context import get_runtime_context
from metatables.migrations import AlembicProviderPhysicalStateError, metadata_for_models
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "revision_baseline"
pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE, models=3)
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


def declare(provider, *classes):
    """Leave the application with exactly these models, as an edit of its source would."""
    models = importlib.import_module(f"{PACKAGE}.models")
    provider.metatable_models = [getattr(models, name) for name in classes]
    provider.target_metadata = metadata_for_models(provider.metatable_models)


def catalog():
    rows = MetaTable.filter_by_body(physical_table_name__contains=f"{PACKAGE}_item")
    return {row.physical_table_name: row.provisioning_status for row in rows}


def upgrade_operations(tmp_path, revision):
    [path] = tmp_path.glob(f"src/{PACKAGE}/migrations/versions/*/{revision}_*.py")
    body = path.read_text().split("def upgrade()")[1].split("def downgrade()")[0]
    return [line.strip() for line in body.splitlines() if "op." in line]


def refused(reason):
    result = CliRunner().invoke(
        app, ["migrations", "revision", "--provider", f"{PACKAGE}.migrations:migration"]
    )
    assert result.exit_code != 0
    assert "Refusing to autogenerate" in str(result.exception)
    assert reason in str(result.exception)


def drop_physically(api_runtime, table):
    uid = UUID(get_runtime_context().data_source["uid"])
    source = api_runtime.app.state.runtime.data_sources.get(uid)
    engine = create_engine(f"sqlite:///{source.connection.path}")
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DROP TABLE {table}")
    engine.dispose()


@pytest.mark.parametrize(
    "models", [("Item", "Item1"), ("Item1",)], ids=["beside-it", "replacing-the-only-table"]
)
def test_adding_a_table_autogenerates_only_its_creation(api_runtime, provider, tmp_path, models):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    declare(provider, *models)
    author(provider, message="add")
    [operation] = upgrade_operations(tmp_path, "0002")
    assert operation.startswith("op.create_table('revision_baseline_item1'")
    assert run_migration(provider)["revision"] == "0002"
    assert catalog()["revision_baseline_item1"] == "active"


def test_a_provider_left_without_tables_can_add_one(api_runtime, provider, tmp_path):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    author(provider, message="drop", autogenerate=False)
    [path] = tmp_path.glob(f"src/{PACKAGE}/migrations/versions/*/0002_*.py")
    path.write_text(
        path.read_text().replace("    pass", "    op.drop_table('revision_baseline_item')", 1)
    )
    declare(provider)
    run_migration(provider)
    assert catalog() == {}
    declare(provider, "Item1")
    author(provider, message="add")
    [operation] = upgrade_operations(tmp_path, "0003")
    assert operation.startswith("op.create_table('revision_baseline_item1'")


def test_invisible_tables_are_refused_and_nothing_is_reserved(api_runtime, provider):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    drop_physically(api_runtime, "revision_baseline_item")
    declare(provider, "Item", "Item1")
    refused("none of its active tables")
    assert catalog() == {"revision_baseline_item": "active"}


def test_an_invisible_baseline_is_refused_when_no_table_is_added(api_runtime, provider):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    drop_physically(api_runtime, "revision_baseline_item")
    refused("none of its active tables")


def test_invisible_version_table_is_refused_and_nothing_is_reserved(api_runtime, provider):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    drop_physically(api_runtime, f"{PACKAGE}_version")
    declare(provider, "Item", "Item1")
    refused("at <none>, not at 0001")
    assert catalog() == {"revision_baseline_item": "active"}


def test_unapplied_revision_is_refused_and_nothing_is_reserved(api_runtime, provider):
    declare(provider, "Item")
    author(provider)
    run_migration(provider)
    declare(provider, "Item", "Item1")
    author(provider, message="add")
    declare(provider, "Item", "Item1", "Item2")
    refused("at 0001, not at 0002")
    assert "revision_baseline_item2" not in catalog()


def test_the_refusals_advice_unblocks_the_revision(api_runtime, provider, tmp_path):
    declare(provider, "Item")
    author(provider)
    declare(provider, "Item", "Item1")
    refused("at <none>, not at 0001")
    assert "revision_baseline_item1" not in catalog()
    # The models are ahead of the history, so finalization reports the table still to author.
    with pytest.raises(AlembicProviderPhysicalStateError, match="physical_table_missing"):
        run_migration(provider)
    author(provider, message="add")
    [operation] = upgrade_operations(tmp_path, "0002")
    assert operation.startswith("op.create_table('revision_baseline_item1'")
    assert run_migration(provider)["revision"] == "0002"
