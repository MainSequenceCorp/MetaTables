"""A revision that renames a time-index table's time or index column (MetaTables #193).

The table's time-index profile names its time and index columns. A revision renames a
column with ``op.alter_column(..., new_column_name=...)``; the profile follows it.
"""

import importlib
from pathlib import Path
from uuid import UUID

import pandas as pd
import pytest

from metatables import TimeIndexMetaTable, TimeIndexTableUpdate, upgrade_application
from metatables.analyst.analysis import describe_table
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "renamed_columns"
SERIES = "series"
STORED = f"{PACKAGE}__{SERIES}"  # what SQLite calls it, in SQL written by hand
pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


def write_models(root, time="time_index", key="key", value="close"):
    (root / "src" / PACKAGE / "models.py").write_text(f"""
from sqlalchemy import Column, DateTime, Float, MetaData, String
from sqlalchemy.orm import declarative_base
from metatables import PlatformTimeIndexMetaTable
Base = declarative_base(metadata=MetaData())


class Item(PlatformTimeIndexMetaTable, Base):
    __tablename__ = '{SERIES}'
    __metatable_identifier__ = '{PACKAGE}.series'
    __metatable_namespace__ = '{PACKAGE}'
    __time_index_name__ = '{time}'
    __index_names__ = ['{time}', '{key}']
    __cadence__ = '1d'
    {time} = Column(DateTime(timezone=True), primary_key=True, nullable=False)
    {key} = Column(String(16), primary_key=True, nullable=False)
    {value} = Column(Float)
""")


def load():
    forget([PACKAGE])
    return importlib.import_module(f"{PACKAGE}.migrations").migration


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    write_models(tmp_path)
    migration = load()
    author(migration)
    assert upgrade_application(migration)["ok"]
    write(["time_index", "key"], [("2026-10-01T00:00:00Z", "AAA", 1.0)])
    yield tmp_path
    forget([PACKAGE])


def series():
    [table] = TimeIndexMetaTable.filter_by_body(identifier=f"{PACKAGE}.series")
    return table


def write(index_names, rows, value="close"):
    table = series()
    update = TimeIndexTableUpdate.get_or_create(
        update_hash="series_v1", output_table_uid=str(table.uid),
        build_configuration={"configuration_schema_version": 2,
                             "table_updater_class_import_path": {"module": PACKAGE, "qualname": "S"}},
    )
    frame = pd.DataFrame([dict(zip([*index_names, value], row)) for row in rows])
    TimeIndexTableUpdate.post_data_frame_in_chunks(
        frame, table_update=update, index_names=index_names, time_index_name=index_names[0])


def revise(root, upgrade, downgrade, *, models):
    migration = load()
    author(migration, message="rename column", autogenerate=False)
    directory = Path(importlib.import_module(f"{PACKAGE}.migrations").__file__).parent
    revision = next(directory.rglob("0002_*.py"))
    script = revision.read_text()
    revision.write_text(script.replace("    pass", upgrade, 1).replace("    pass", downgrade, 1))
    models()
    return load()


def profile_everywhere(api_runtime, table):
    """The profile as the catalog row, the table response, its contract and the Analyst see it."""
    from metatables.api.backend.persistence.models import TimeIndexTable
    with api_runtime.app.state.runtime.bootstrap.factory() as session:
        row = session.get(TimeIndexTable, UUID(str(table.uid)))
        stored = (row.time_index_name, list(row.index_names))
    authored = table.table_contract["authoring"]["time_indexed"]

    def api(method, path, **_kwargs):
        if path.endswith("schema-graph"):
            return {"nodes": [], "edges": []}
        return table.model_dump(mode="json")

    described = describe_table(api, str(table.uid))["time_index"]  # name, index_names
    return {
        "catalog": stored,
        "response": (table.time_indexed_profile.time_index_name,
                     list(table.time_indexed_profile.index_names)),
        "contract": (authored["time_index_name"], list(authored["index_names"])),
        "analyst": (described["name"], list(described["index_names"])),
    }


@pytest.mark.parametrize("old, new, models", [
    ("key", "symbol", {"key": "symbol"}),
    ("time_index", "observed_at", {"time": "observed_at"}),
], ids=["index-column", "time-column"])
def test_a_renamed_index_column_stays_in_the_profile(api_runtime, provider, old, new, models):
    uid = series().uid
    migration = revise(
        provider,
        f"    op.alter_column('{SERIES}', '{old}', new_column_name='{new}', schema='{PACKAGE}')",
        f"    op.alter_column('{SERIES}', '{new}', new_column_name='{old}', schema='{PACKAGE}')",
        models=lambda: write_models(provider, **models),
    )
    result = upgrade_application(migration)
    assert result["ok"] and result["revision"] == "0002", result
    table = series()
    assert table.uid == uid
    time, key = models.get("time", "time_index"), models.get("key", "key")
    assert profile_everywhere(api_runtime, table) == {
        place: (time, [time, key]) for place in ("catalog", "response", "contract", "analyst")}
    # Reads and writes go through the profile's names.
    write([time, key], [("2026-10-02T00:00:00Z", "AAA", 2.0)])
    read = series().get_data_between_dates_from_api()
    assert sorted(read["close"]) == [1.0, 2.0]
    assert {time, key} <= {*read.columns, *read.index.names}


def test_a_rename_written_in_sql_is_followed(api_runtime, provider):
    migration = revise(
        provider,
        f"    op.execute('ALTER TABLE {STORED} RENAME COLUMN key TO symbol')",
        f"    op.execute('ALTER TABLE {STORED} RENAME symbol TO key')",
        models=lambda: write_models(provider, key="symbol"),
    )
    result = upgrade_application(migration)
    assert result["ok"] and result["renamed_columns"] == {series().uid: {"key": "symbol"}}
    assert profile_everywhere(api_runtime, series())["catalog"] == ("time_index", ["time_index", "symbol"])
    down = run_migration(migration, operation="downgrade", revision="0001")
    assert down["ok"] and down["renamed_columns"] == {series().uid: {"symbol": "key"}}


def test_a_downgrade_gives_the_columns_their_old_names_back(api_runtime, provider):
    uid = series().uid
    migration = revise(
        provider,
        f"    op.alter_column('{SERIES}', 'key', new_column_name='symbol', schema='{PACKAGE}')",
        f"    op.alter_column('{SERIES}', 'symbol', new_column_name='key', schema='{PACKAGE}')",
        models=lambda: write_models(provider, key="symbol"),
    )
    assert upgrade_application(migration)["renamed_columns"] == {uid: {"key": "symbol"}}
    down = run_migration(migration, operation="downgrade", revision="0001")
    assert down["ok"] and down["renamed_columns"] == {uid: {"symbol": "key"}}
    assert profile_everywhere(api_runtime, series()) == {
        place: ("time_index", ["time_index", "key"])
        for place in ("catalog", "response", "contract", "analyst")}
    assert sorted(series().get_data_between_dates_from_api()["close"]) == [1.0]
    again = upgrade_application(migration)
    assert again["ok"] and again["renamed_columns"] == {uid: {"key": "symbol"}}
    assert profile_everywhere(api_runtime, series())["catalog"] == ("time_index", ["time_index", "symbol"])


def test_what_the_catalog_holds_about_a_column_follows_its_rename(api_runtime, provider):
    """Descriptions and labels a person gave the columns, through the API or the Admin."""
    table = series()
    contract = {key: value for key, value in table.table_contract.items() if key != "physical"}
    contract["columns"] = [{**column, "description": f"About {column['name']}.",
                            "label": column["name"].title()} for column in contract["columns"]]
    table.patch(table_contract=contract)
    migration = revise(
        provider,
        f"    op.alter_column('{SERIES}', 'key', new_column_name='symbol', schema='{PACKAGE}')\n"
        f"    op.alter_column('{SERIES}', 'close', new_column_name='last', schema='{PACKAGE}')",
        f"    op.alter_column('{SERIES}', 'symbol', new_column_name='key', schema='{PACKAGE}')\n"
        f"    op.alter_column('{SERIES}', 'last', new_column_name='close', schema='{PACKAGE}')",
        models=lambda: write_models(provider, key="symbol", value="last"),
    )
    result = upgrade_application(migration)
    assert result["ok"] and result["renamed_columns"] == {
        table.uid: {"key": "symbol", "close": "last"}}
    after = series()
    for columns in ({column["name"]: column for column in after.table_contract["columns"]},
                    {column.name: column.model_dump() for column in after.columns}):
        assert {name: (column["description"], column["label"]) for name, column in columns.items()} == {
            "time_index": ("About time_index.", "Time_Index"),
            "symbol": ("About key.", "Key"),
            "last": ("About close.", "Close"),
        }
    write(["time_index", "symbol"], [("2026-10-02T00:00:00Z", "AAA", 2.0)], value="last")
    assert sorted(series().get_data_between_dates_from_api()["last"]) == [1.0, 2.0]


@pytest.mark.parametrize("upgrade", [
    f"    op.drop_column('{SERIES}', 'key', schema='{PACKAGE}')\n"
    f"    op.add_column('{SERIES}', sa.Column('symbol', sa.String(16), nullable=False), schema='{PACKAGE}')",
    None,
], ids=["drop-and-add", "no-revision"])
def test_a_model_whose_index_columns_the_revisions_do_not_rename_fails_before_any_ddl(
        api_runtime, provider, upgrade):
    """An autogenerated drop and add, or a model edited with no revision at all."""
    if upgrade is None:
        write_models(provider, key="symbol")
        migration = load()
    else:
        migration = revise(provider, upgrade, "    pass",
                           models=lambda: write_models(provider, key="symbol"))
    with pytest.raises(ValueError, match=(
            r"declares the time-index columns \['time_index', 'symbol'\], but "
            rf"{PACKAGE}.{SERIES} has \['time_index', 'key'\].*op.alter_column")):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert profile_everywhere(api_runtime, series())["catalog"] == ("time_index", ["time_index", "key"])
    assert sorted(series().get_data_between_dates_from_api()["close"]) == [1.0]


def test_finalization_refuses_a_profile_naming_a_column_the_table_lacks(api_runtime, provider):
    """A rename the revisions do not show, under a model that did not follow it: the DDL
    ran, and finalization says so instead of answering ok."""
    migration = revise(
        provider,
        f"    op.get_bind().exec_driver_sql('ALTER TABLE {STORED} RENAME COLUMN key TO symbol')",
        "    pass",
        models=lambda: write_models(provider),
    )
    with pytest.raises(Exception, match="time-index profile names key, which .* does not have"):
        upgrade_application(migration)
    assert profile_everywhere(api_runtime, series())["catalog"] == ("time_index", ["time_index", "key"])
