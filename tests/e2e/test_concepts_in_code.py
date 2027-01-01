"""The concept name and example queries a model declares, from code to the catalog (ADR 0041)."""

import importlib
import logging

import pytest

from metatables import MetaTable, upgrade_application
from metatables.api.backend.persistence import table_events
from metatables.migrations.runner import run_migration
from metatables.models.sqlalchemy_contracts import resolve_concept
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "shop"
EXAMPLE = {"name": "How many?", "description": "All items.", "sql": "SELECT count(*) FROM shop__item"}
sqlite = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


def load():
    forget([PACKAGE])
    return importlib.import_module(f"{PACKAGE}.migrations").migration


@pytest.fixture
def declare(tmp_path, monkeypatch):
    """Write the attributes below the table name and load the provider again."""
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    models = tmp_path / "src" / PACKAGE / "models.py"
    plain = models.read_text()

    def write(**attributes):
        lines = "".join(f"    __metatable_{key}__ = {value!r}\n" for key, value in attributes.items())
        models.write_text(plain.replace("    __metatable_namespace__", lines + "    __metatable_namespace__"))
        return load()

    yield write
    forget([PACKAGE])


@pytest.fixture
def deployed():
    seen = []
    table_events.subscribe_deployments(seen.append)
    yield seen
    table_events.unsubscribe_deployments(seen.append)


def item():
    [table] = MetaTable.filter(physical_table_name="shop__item")
    return table


@sqlite
def test_a_deployment_saves_changes_and_clears_them(api_runtime, declare, deployed):
    migration = declare(concept_name="Shop Item", example_queries=[EXAMPLE])
    author(migration)
    assert upgrade_application(migration)["ok"]
    assert item().concept_name == "Shop Item" and item().example_queries == [EXAMPLE]
    assert deployed == [migration.migration_provider_key]

    # No revision is pending: the deployment is announced all the same, and nothing is sent.
    again = upgrade_application(migration)
    assert again["ok"] and not again["migrated"]
    assert len(deployed) == 2

    migration = declare(concept_name="Product")
    assert not upgrade_application(migration)["migrated"]
    assert item().concept_name == "Product" and item().example_queries == []

    assert upgrade_application(declare())["ok"]
    assert item().concept_name is None


@sqlite
def test_an_older_api_is_not_sent_what_it_would_refuse(api_runtime, declare, monkeypatch, caplog):
    migration = declare(concept_name="Shop Item")
    author(migration)
    sent = []
    finalize = MetaTable.finalize_managed.__func__

    def record(cls, *args, **kwargs):
        sent.append(kwargs.get("authored_metadata") or getattr(args[0], "authored_metadata", None))
        return finalize(cls, *args, **kwargs)

    monkeypatch.setattr(MetaTable, "finalize_managed", classmethod(record))
    monkeypatch.setattr(
        MetaTable, "model_fields_set",
        property(lambda table: table.__pydantic_fields_set__ - {"concept_name", "example_queries"}))
    with caplog.at_level(logging.WARNING):
        assert upgrade_application(migration)["ok"]
    assert sent and "concept_name" not in str(sent)
    assert "shop.item" in caplog.text and "Upgrade the API" in caplog.text
    monkeypatch.undo()


@sqlite
def test_a_wrong_declaration_fails_before_any_ddl(api_runtime, declare):
    author(declare())
    migration = declare(example_queries=[{"name": "How many?", "sql": "SELECT 1"}])
    with pytest.raises(ValueError, match="Item.__metatable_example_queries__ needs exactly"):
        upgrade_application(migration)
    assert run_migration(declare(), operation="current")["revisions"] == []


def model(**attributes):
    return type("Model", (), {f"__metatable_{key}__": value for key, value in attributes.items()})


def test_what_a_model_declares():
    assert resolve_concept(model()) == {"concept_name": None, "example_queries": []}
    declared = resolve_concept(model(concept_name=" Sales  Order ", example_queries=(EXAMPLE,)))
    assert declared == {"concept_name": "Sales Order", "example_queries": [EXAMPLE]}


@pytest.mark.parametrize("attributes", [
    dict(concept_name=""), dict(concept_name=7), dict(concept_name="x" * 256),
    dict(example_queries=EXAMPLE), dict(example_queries="SELECT 1"),
    dict(example_queries=[{**EXAMPLE, "sql": " "}]), dict(example_queries=[{**EXAMPLE, "table": "x"}]),
    dict(example_queries=[EXAMPLE, EXAMPLE]),
])
def test_what_a_model_cannot_declare(attributes):
    with pytest.raises(ValueError, match="Model.__metatable_"):
        resolve_concept(model(**attributes))
