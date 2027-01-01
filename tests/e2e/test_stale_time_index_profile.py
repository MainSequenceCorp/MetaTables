"""An upgrade corrects a time-index profile an older upgrade left behind (MetaTables #197).

Before 0.1.94 a revision that gave a time-index table another key upgraded with ``ok``,
and the profile kept the old columns. The profile is stale when the table has no unique
key over the columns it names and has one over the columns the model declares.
"""

import importlib
from uuid import UUID

import pytest

from metatables import MetaTable, upgrade_application
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_column_rename import (
    PACKAGE,
    SERIES,
    STORED,
    load,
    profile_everywhere,
    revise,
    series,
    write,
)
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
OLD, NEW = ["time_index", "key"], ["time_index", "order_uid"]


def write_models(root, key="key", *, columns=(), layout=None):
    """The model keyed by ``(time_index, key)``, with ``columns`` beside its value."""
    (root / "src" / PACKAGE / "models.py").write_text(f"""
from sqlalchemy import Column, DateTime, Float, MetaData, String
from sqlalchemy.orm import declarative_base
from metatables import PlatformTimeIndexMetaTable
Base = declarative_base(metadata=MetaData())


class Item(PlatformTimeIndexMetaTable, Base):
    __tablename__ = '{SERIES}'
    __metatable_identifier__ = '{PACKAGE}.series'
    __metatable_namespace__ = '{PACKAGE}'
    __time_index_name__ = 'time_index'
    __index_names__ = ['time_index', '{key}']
    __cadence__ = '1d'
    __storage_layout__ = {layout!r}
    time_index = Column(DateTime(timezone=True), primary_key=True, nullable=False)
    {key} = Column(String(16), primary_key=True, nullable=False)
    close = Column(Float)
""" + "".join(f"    {name} = Column(String(16))\n" for name in columns))


def rekey(old, new, *, keep_old):
    """A revision that adds ``new``, fills it from ``old`` and makes it the table's key."""
    old_column = (f"batch.alter_column('{old}', existing_type=sa.String(16), nullable=True)" if keep_old
                  else f"batch.drop_column('{old}')")
    return f"""    with op.batch_alter_table('{SERIES}', schema='{PACKAGE}') as batch:
        batch.add_column(sa.Column('{new}', sa.String(16), nullable=True))
    op.execute("UPDATE {STORED} SET {new} = 'uid-' || {old}")
    for index in sa.inspect(op.get_bind()).get_indexes('{SERIES}', schema='{PACKAGE}'):
        op.drop_index(index['name'], table_name='{SERIES}', schema='{PACKAGE}')
    with op.batch_alter_table('{SERIES}', schema='{PACKAGE}') as batch:
        batch.alter_column('{new}', existing_type=sa.String(16), nullable=False)
        {old_column}
        batch.create_primary_key('pk_{SERIES}', ['time_index', '{new}'])
        batch.create_index('uix_{SERIES}_{new}', ['time_index', '{new}'], unique=True)"""


def catalog_profile(api_runtime, uid, *, set_to=None):
    """The catalog's profile row; with ``set_to``, first written as given."""
    from metatables.api.backend.persistence.models import MetaTable, TimeIndexTable
    with api_runtime.app.state.runtime.bootstrap.factory() as session:
        row = session.get(TimeIndexTable, UUID(str(uid)))
        if set_to is not None:
            for field, value in set_to.items():
                setattr(row, field, value)
            table = session.get(MetaTable, UUID(str(uid)))
            contract = table.table_contract
            table.table_contract = {**contract, "authoring": {**contract["authoring"], "time_indexed": {
                **contract["authoring"]["time_indexed"], "index_names": set_to["index_names"]}}}
            session.commit()
        return {field: getattr(row, field) for field in (
            "time_index_name", "index_names", "storage_layout", "index_stats")}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    write_models(tmp_path)
    migration = load()
    author(migration)
    assert upgrade_application(migration)["ok"]
    write(OLD, [("2026-10-01T00:00:00Z", "AAA", 1.0), ("2026-10-02T00:00:00Z", "BBB", 2.0)])
    yield tmp_path
    forget([PACKAGE])


def leave_stale(api_runtime, root, *, keep_old=False):
    """Re-key the table to ``order_uid`` and leave the catalog as 0.1.93 did.

    That release finalized the table's new columns and keys and kept the old profile, so
    the profile is given the new names for this one upgrade and its old ones back after.
    """
    table = series()
    before = catalog_profile(api_runtime, table.uid)
    migration = revise(root, rekey("key", "order_uid", keep_old=keep_old), "    pass",
                       models=lambda: write_models(root, "order_uid", columns=["key"] if keep_old else ()))
    catalog_profile(api_runtime, table.uid, set_to={**before, "index_names": NEW})
    assert upgrade_application(migration)["revision"] == "0002"
    catalog_profile(api_runtime, table.uid, set_to=before)
    names = [column["name"] for column in series().table_contract["columns"]]
    assert "order_uid" in names and ("key" in names) is keep_old
    return table.uid


def add_revision(root, message, upgrade):
    """One more revision after the stale one."""
    migration = load()
    author(migration, message=message, autogenerate=False)
    versions = root / "src" / PACKAGE / "migrations"
    revision = next(versions.rglob("0003_*.py"))
    revision.write_text(revision.read_text().replace("    pass", upgrade, 1))
    importlib.invalidate_caches()
    return load()


@pytest.mark.parametrize("keep_old", [False, True], ids=["old-column-dropped", "old-column-kept"])
def test_an_upgrade_with_no_new_revision_corrects_the_profile(api_runtime, provider, keep_old):
    uid = leave_stale(api_runtime, provider, keep_old=keep_old)
    assert catalog_profile(api_runtime, uid)["index_names"] == OLD
    result = upgrade_application(load())
    assert result["ok"] and result["revision"] == "0002", result
    assert result["corrected_time_indexes"] == {uid: {"from": OLD, "to": NEW}}
    table = series()
    assert table.uid == uid
    assert profile_everywhere(api_runtime, table) == {
        place: ("time_index", NEW) for place in ("catalog", "response", "contract", "analyst")}
    write(NEW, [("2026-10-03T00:00:00Z", "uid-AAA", 3.0)])
    assert sorted(series().get_data_between_dates_from_api()["close"]) == [1.0, 2.0, 3.0]
    # Once corrected there is nothing left to correct.
    assert upgrade_application(load())["corrected_time_indexes"] == {}


def test_an_upgrade_with_an_unrelated_revision_corrects_the_profile(api_runtime, provider):
    uid = leave_stale(api_runtime, provider)
    write_models(provider, "order_uid", columns=["venue"])
    migration = add_revision(
        provider, "add venue", f"    op.add_column('{SERIES}', sa.Column('venue', sa.String(16)), schema='{PACKAGE}')")
    result = upgrade_application(migration)
    assert result["ok"] and result["revision"] == "0003"
    assert result["corrected_time_indexes"] == {uid: {"from": OLD, "to": NEW}}
    assert profile_everywhere(api_runtime, series())["catalog"] == ("time_index", NEW)


def test_a_pending_revision_the_replay_cannot_follow_does_not_block_the_correction(api_runtime, provider):
    """The table has the declared key before the run, so there is nothing to guess."""
    uid = leave_stale(api_runtime, provider)
    migration = add_revision(
        provider, "read rows",
        f"    assert op.get_bind().execute(sa.text('SELECT count(*) FROM {STORED}')).scalar_one() == 2")
    assert any(event.kind == "lost" for event in migration.revisions().events({"0003"}))
    result = upgrade_application(migration)
    assert result["ok"] and result["corrected_time_indexes"] == {uid: {"from": OLD, "to": NEW}}


def test_a_pending_rename_of_the_new_key_is_followed(api_runtime, provider):
    uid = leave_stale(api_runtime, provider)
    write_models(provider, "order_id")
    migration = add_revision(
        provider, "rename", f"    op.alter_column('{SERIES}', 'order_uid', new_column_name='order_id', schema='{PACKAGE}')")
    result = upgrade_application(migration)
    assert result["ok"] and result["renamed_columns"] == {uid: {"order_uid": "order_id"}}
    assert profile_everywhere(api_runtime, series()) == {
        place: ("time_index", ["time_index", "order_id"])
        for place in ("catalog", "response", "contract", "analyst")}


def test_statistics_are_rebuilt_for_the_new_key_and_partitioning_stays(api_runtime, provider):
    """Progress kept by the old column's values would send updaters to the wrong place."""
    uid = leave_stale(api_runtime, provider)
    stale = catalog_profile(api_runtime, uid)
    assert set(stale["index_stats"]["index_progress"]) == {"AAA", "BBB"}
    catalog_profile(api_runtime, uid, set_to={**stale, "storage_layout": {
        **stale["storage_layout"], "partitioning": {"strategy": "none"}}})
    assert upgrade_application(load())["ok"]
    profile = catalog_profile(api_runtime, uid)
    assert set(profile["index_stats"]["index_progress"]) == {"uid-AAA", "uid-BBB"}
    assert profile["index_stats"]["_GLOBAL_"] == stale["index_stats"]["_GLOBAL_"]
    layout = profile["storage_layout"]
    assert layout["uniqueness"]["columns"] == NEW
    assert layout["identity_dimensions"] == layout["index_progress"]["grain"] == ["order_uid"]
    assert layout["partitioning"] == {"strategy": "none"}


def test_statistics_that_cannot_be_rebuilt_are_empty_not_stale(api_runtime, provider, monkeypatch):
    from metatables.api.app.routes import managed_finalize

    def fail(**_command):
        raise RuntimeError("no connection")

    uid = leave_stale(api_runtime, provider)
    monkeypatch.setattr(managed_finalize, "rebuild_index_statistics", fail)
    assert upgrade_application(load())["ok"]
    profile = catalog_profile(api_runtime, uid)
    assert profile["index_names"] == NEW and profile["index_stats"] == {}
    write(NEW, [("2026-10-03T00:00:00Z", "uid-AAA", 3.0)])
    assert set(catalog_profile(api_runtime, uid)["index_stats"]["index_progress"]) == {"uid-AAA", "uid-BBB"}


def test_another_key_for_a_stale_table_is_still_refused_before_any_ddl(api_runtime, provider):
    uid = leave_stale(api_runtime, provider)
    write_models(provider, "venue")
    migration = add_revision(provider, "another key", rekey("order_uid", "venue", keep_old=False))
    with pytest.raises(ValueError, match="time-index columns.*Nothing was migrated"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0002"]
    assert catalog_profile(api_runtime, uid)["index_names"] == OLD


def test_finalization_refuses_a_key_the_table_does_not_have(api_runtime, provider):
    """The API looks at the table itself, whatever a client says about the profile."""
    table = series()
    migration = load()
    answer = MetaTable.finalize_managed(
        meta_table_uids=[str(table.uid)],
        migration_package=migration.package,
        migration_namespace=migration.migration_namespace,
        alembic_version_meta_table_uid=str(table.alembic_version_meta_table_uid),
        time_index_profiles={str(table.uid): {
            "time_index_name": "time_index", "index_names": ["time_index", "close"]}},
    )
    assert not answer.ok
    [row] = answer.tables
    assert row.error["code"] == "time_index_key_missing"
    assert catalog_profile(api_runtime, table.uid)["index_names"] == OLD
