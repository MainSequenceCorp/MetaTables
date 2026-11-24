"""An upgrade stores the cadence the model declares, including none (issue #131)."""

import importlib
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from metatables import TimeIndexMetaTable, upgrade_application
from metatables.analyst.analysis import describe_table
from metatables.api.backend.persistence.models import MetaTableSearchDocument
from metatables.models.meta_table import MetaTable
from metatables.models.payloads import ManagedMetaTableFinalizeRequest
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_migration_metadata_and_downgrade import capture_writes
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "cadence_refresh"
pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    (tmp_path / "src" / PACKAGE / "models.py").write_text(f"""
from sqlalchemy import Column, DateTime, MetaData, String
from sqlalchemy.orm import declarative_base
from metatables import PlatformTimeIndexMetaTable
Base = declarative_base(metadata=MetaData())


class Item(PlatformTimeIndexMetaTable, Base):
    __tablename__ = '{PACKAGE}_series'
    __metatable_identifier__ = '{PACKAGE}.series'
    __metatable_namespace__ = '{PACKAGE}'
    __metatable_description__ = 'First description.'
    __time_index_name__ = 'time_index'
    __index_names__ = ['time_index', 'key']
    time_index = Column(DateTime(timezone=True), primary_key=True, nullable=False)
    key = Column(String(16), primary_key=True, nullable=False)
""")
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


def declare(provider, monkeypatch, cadence):
    monkeypatch.setattr(provider.metatable_models[0], "__cadence__", cadence)


def assert_cadence(api_runtime, expected):
    """The table response, the Analyst's reading of it, the contract and the search document."""
    [table] = TimeIndexMetaTable.filter_by_body(identifier=f"{PACKAGE}.series")
    assert table.cadence == expected
    assert table.time_indexed_profile.cadence == expected
    assert table.table_contract["authoring"]["time_indexed"].get("cadence") == expected

    def api(method, path, **_kwargs):
        if path.endswith("schema-graph"):
            return {"nodes": [], "edges": []}
        return table.model_dump(mode="json")

    assert describe_table(api, str(table.uid))["time_index"]["cadence"] == expected
    with Session(api_runtime.app.state.runtime.bootstrap.engine) as session:
        document = session.get(MetaTableSearchDocument, UUID(table.uid)).document
    suffix = f", cadence {expected}" if expected else ""
    assert f"Time index: time_index{suffix}" in document.splitlines()
    return table


@pytest.mark.parametrize(
    "first, then",
    [(None, "1d"), ("5m", "1d"), ("5m", None)],
    ids=["declared-later", "changed", "dropped"],
)
def test_upgrade_stores_the_declared_cadence(api_runtime, provider, monkeypatch, first, then):
    declare(provider, monkeypatch, first)
    author(provider)
    upgrade_application(provider)
    assert_cadence(api_runtime, first)
    declare(provider, monkeypatch, then)
    result = upgrade_application(provider)
    assert result["ok"] and not result["migrated"]
    assert [row["cadence"] for row in result["tables"] if row["time_indexed"]] == [then]
    assert_cadence(api_runtime, then)
    assert provider.metatable_models[0].get_meta_table().cadence == then
    engine = api_runtime.app.state.runtime.bootstrap.engine
    statements, record = capture_writes(engine)
    try:
        assert upgrade_application(provider)["ok"]
        assert statements == []  # An equal cadence writes nothing.
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_a_cadence_changed_before_the_first_upgrade_is_stored(api_runtime, provider, monkeypatch):
    declare(provider, monkeypatch, "5m")
    author(provider)  # reserves the table with 5m
    declare(provider, monkeypatch, "1D")
    upgrade_application(provider)
    assert_cadence(api_runtime, "1d")


@pytest.mark.parametrize(
    "authored", [None, {"description": "Second description."}], ids=["none", "without-cadence"]
)
def test_finalization_without_a_declared_cadence_keeps_it(
    api_runtime, provider, monkeypatch, authored
):
    declare(provider, monkeypatch, "5m")
    author(provider)
    upgrade_application(provider)
    table = assert_cadence(api_runtime, "5m")
    response = MetaTable.finalize_managed(
        ManagedMetaTableFinalizeRequest(
            meta_table_uids=[table.uid],
            migration_provider_key=provider.migration_provider_key,
            authored_metadata={table.uid: authored} if authored else None,
        )
    )
    assert response.ok
    assert_cadence(api_runtime, "5m")


def test_the_api_refuses_a_cadence_it_could_not_read_back(api_runtime, provider, monkeypatch):
    declare(provider, monkeypatch, "5m")
    author(provider)
    upgrade_application(provider)
    table = assert_cadence(api_runtime, "5m")
    with pytest.raises(Exception, match="cadence"):
        MetaTable.finalize_managed(
            ManagedMetaTableFinalizeRequest(
                meta_table_uids=[table.uid],
                authored_metadata={table.uid: {"cadence": "daily"}},
            )
        )
    assert_cadence(api_runtime, "5m")
