"""The refusal of a plain delete names the two ways that retire a table (issue #132)."""

import importlib

import pytest
from mainsequence.client.exceptions import ConflictError

from metatables import MetaTable, upgrade_application
from metatables.migrations import AlembicProviderPhysicalStateError, metadata_for_models
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "retire_table"
pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


@pytest.fixture
def provider(tmp_path, monkeypatch, api_runtime):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE, models=2)
    provider = importlib.import_module(f"{PACKAGE}.migrations").migration
    author(provider)
    upgrade_application(provider)
    yield provider
    forget([PACKAGE])


def keep(provider, *models):
    """Leave the application with these models, in the registry and in the metadata."""
    provider.metatable_models = list(models)
    provider.target_metadata = metadata_for_models(provider.metatable_models)


def tables():
    rows = MetaTable.filter_by_body(physical_table_name__contains=PACKAGE)
    return {row.identifier for row in rows}


def test_plain_delete_names_both_supported_paths(api_runtime, provider):
    table = MetaTable.get(identifier=f"{PACKAGE}.item1")
    with pytest.raises(ConflictError) as refusal:
        table.delete()
    detail = refusal.value.response.json()["detail"]
    assert "provider reset" not in detail
    assert "revision of its migration provider" in detail
    assert "delete_with_cascade" in detail
    assert "confirm_cascade_delete=True" in detail
    assert "override_schema_management_protection=True" in detail
    assert f"{PACKAGE}.item1" in tables()


def test_a_drop_revision_of_the_provider_retires_the_table(api_runtime, provider, tmp_path):
    keep(provider, provider.metatable_models[0])
    author(provider, message="retire", autogenerate=False)
    [path] = tmp_path.glob(f"src/{PACKAGE}/migrations/versions/*/0002_*.py")
    path.write_text(
        path.read_text().replace("    pass", f"    op.drop_table('item1', schema='{PACKAGE}')", 1)
    )
    assert upgrade_application(provider)["revision"] == "0002"
    assert tables() == {f"{PACKAGE}.item", f"{PACKAGE}.version"}


def test_a_confirmed_override_retires_the_table(api_runtime, provider, monkeypatch):
    table = MetaTable.get(identifier=f"{PACKAGE}.item1")
    table.delete_with_cascade(
        confirm_cascade_delete=True, override_schema_management_protection=True
    )
    assert tables() == {f"{PACKAGE}.item", f"{PACKAGE}.version"}
    for name in ("__metatable__", "__metatable_uid__"):  # the next upgrade is a new process
        monkeypatch.setattr(provider.metatable_models[1], name, None)
    # As documented: the history is untouched, so the model has to go too.
    with pytest.raises(AlembicProviderPhysicalStateError, match="physical_table_missing"):
        upgrade_application(provider)
    keep(provider, provider.metatable_models[0])
    assert upgrade_application(provider)["ok"]


def test_overriding_on_the_version_table_removes_the_whole_provider(api_runtime, provider):
    root = MetaTable.get(identifier=f"{PACKAGE}.version")
    impact = root.get_impact(action="drop_table", override_schema_management_protection=True)
    assert impact.allowed
    root.delete_with_cascade(confirm_cascade_delete=True, override_schema_management_protection=True)
    assert tables() == set()
