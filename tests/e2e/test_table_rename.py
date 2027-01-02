"""A table a revision renames keeps its MetaTable and uid (MetaTables #192, ADR 0037)."""

import importlib
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import create_engine, inspect
from typer.testing import CliRunner

from metatables import MetaTable, upgrade_application
from metatables.cli.app import app
from metatables.client.runtime_context import get_runtime_context
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author, forget, scaffold_provider
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "renamed_tables"
OLD, NEW = "item", "renamed"


def stored(name):
    """What SQLite calls the namespace's table ``name`` (ADR 0042)."""
    return f"{PACKAGE}__{name}"


def moved(old, new):
    return {"from": stored(old), "to": stored(new)}


pytestmark = pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)


def write_models(root, item_table, identifier="item", *, item_columns="", child=True, extra=""):
    """``Item`` named ``item_table``, a ``Child`` that references it, and ``extra`` models.

    With ``identifier=None`` the item writes none, as ADR 0041 allows.
    """
    models = ["Item", *(["Child"] if child else []),
              *(line.split("(")[0][6:] for line in extra.splitlines() if line.startswith("class "))]
    (root / "src" / PACKAGE / "models.py").write_text(f"""
from datetime import datetime
from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, MetaData, String
from sqlalchemy.orm import declarative_base
from metatables import PlatformManagedMetaTable, PlatformTimeIndexMetaTable
Base = declarative_base(metadata=MetaData())


class Item(PlatformManagedMetaTable, Base):
    __tablename__ = '{item_table}'
    __metatable_identifier__ = {identifier and f"{PACKAGE}.{identifier}"!r}
    __metatable_namespace__ = '{PACKAGE}'
    __metatable_description__ = 'Items.'
    __metatable_labels__ = ['inventory']
    id = Column(Integer, primary_key=True)
    name = Column(String(32))
{item_columns}
""" + (f"""

class Child(PlatformManagedMetaTable, Base):
    __tablename__ = 'child'
    __metatable_identifier__ = '{PACKAGE}.child'
    __metatable_namespace__ = '{PACKAGE}'
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey('{PACKAGE}.{item_table}.id'))
""" if child else "") + extra)
    (root / "src" / PACKAGE / "migrations" / "registry.py").write_text(
        f"from {PACKAGE}.models import {', '.join(models)}\n"
        f"def metatable_provider_models():\n    return [{', '.join(models)}]\n"
    )


def load():
    forget([PACKAGE])
    return importlib.import_module(f"{PACKAGE}.migrations").migration


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    write_models(tmp_path, OLD)
    migration = load()
    author(migration)
    assert upgrade_application(migration)["ok"]
    yield tmp_path
    forget([PACKAGE])


def revise(root, upgrade, downgrade, *, number="0002", models=None):
    """A handwritten revision ``number``, and the models renamed to match it."""
    migration = load()
    author(migration, message="rename", autogenerate=False)
    directory = Path(importlib.import_module(f"{PACKAGE}.migrations").__file__).parent
    revision = next(directory.rglob(f"{number}_*.py"))
    script = revision.read_text()
    revision.write_text(script.replace("    pass", upgrade, 1).replace("    pass", downgrade, 1))
    (models or (lambda: write_models(root, NEW)))()
    return load()


def test_autogenerate_refuses_a_renamed_model_that_keeps_its_identifier(api_runtime, provider):
    write_models(provider, NEW)
    load()
    result = CliRunner().invoke(app, [
        "migrations", "revision", "--provider", f"{PACKAGE}.migrations:migration",
        "--message", "rename", "--autogenerate"])
    assert result.exit_code != 0
    assert f"Identifier {PACKAGE}.item is already in use" in f"{result.output}{result.exception}"
    assert not MetaTable.filter(physical_table_name=stored(NEW))


def test_a_reservation_made_while_authoring_gives_way_to_the_rename(api_runtime, provider):
    uid = one_item(OLD).uid
    write_models(provider, NEW, identifier="renamed")
    migration = load()
    author(migration, message="rename")  # autogenerate against the runtime reserves NEW
    [reserved] = MetaTable.filter(physical_table_name=stored(NEW))
    assert reserved.provisioning_status == "reserved" and reserved.uid != uid
    directory = Path(importlib.import_module(f"{PACKAGE}.migrations").__file__).parent
    revision = next(directory.rglob("0002_*.py"))
    script = revision.read_text()  # autogenerate wrote a drop and a create: write the rename
    revision.write_text(script[:script.index("def upgrade")] + (
        f"def upgrade():\n    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')\n\n\n"
        f"def downgrade():\n    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')\n"))
    result = upgrade_application(load())
    assert result["ok"] and result["renamed_tables"] == {uid: moved(OLD, NEW)}
    assert one_item(NEW).uid == uid
    assert not MetaTable.filter(uid=reserved.uid)


def autogenerate(message="next"):
    return CliRunner().invoke(app, [
        "migrations", "revision", "--provider", f"{PACKAGE}.migrations:migration",
        "--message", message, "--autogenerate"])


def table_named(name):
    found = MetaTable.filter(physical_table_name=stored(name))
    return found[0] if found else None


@pytest.fixture
def without_identifier(tmp_path, monkeypatch):
    """A provider whose table ``OLD`` writes no identifier (ADR 0041)."""
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    write_models(tmp_path, OLD, identifier=None, child=False)
    migration = load()
    author(migration)
    assert upgrade_application(migration)["ok"]
    yield tmp_path
    forget([PACKAGE])


def test_a_table_without_an_identifier_gets_its_table_name(api_runtime, without_identifier):
    table = table_named(OLD)
    assert table.identifier == stored(OLD) and table.provisioning_status == "active"
    assert upgrade_application(load())["ok"]
    assert table_named(OLD).uid == table.uid


def test_removing_the_identifier_from_code_keeps_the_stored_one(api_runtime, provider):
    before = one_item(OLD)
    write_models(provider, OLD, identifier=None)
    assert upgrade_application(load())["ok"]
    assert one_item(OLD).uid == before.uid


def test_authoring_refuses_an_unwritten_rename_without_an_identifier(api_runtime, without_identifier):
    write_models(without_identifier, NEW, identifier=None, child=False)
    load()
    result = autogenerate()
    assert result.exit_code != 0
    message = str(result.exception)
    assert f"op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')" in message and "looks renamed" in message
    assert table_named(NEW) is None


@pytest.mark.parametrize("drop", ["", f"\n    op.drop_table('{OLD}', schema='{PACKAGE}')"], ids=["create", "drop"])
def test_an_unwritten_rename_in_a_release_fails_before_any_ddl(api_runtime, without_identifier, drop):
    uid = table_named(OLD).uid
    # Autogenerate writes only the new table; dropping the old one as well loses its rows.
    migration = revise(
        without_identifier,
        f"    op.create_table('{NEW}', sa.Column('id', sa.Integer(), primary_key=True), "
        f"sa.Column('name', sa.String(32)), schema='{PACKAGE}')" + drop,
        "    pass",
        models=lambda: write_models(without_identifier, NEW, identifier=None, child=False))
    with pytest.raises(ValueError, match=f"{PACKAGE}.{OLD} looks renamed.*Nothing was migrated"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and not has_table(api_runtime, NEW)
    assert table_named(OLD).uid == uid and table_named(NEW) is None


def test_a_written_rename_without_an_identifier_keeps_the_metatable(api_runtime, without_identifier):
    uid = table_named(OLD).uid
    migration = revise(
        without_identifier, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
        f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')",
        models=lambda: write_models(without_identifier, NEW, identifier=None, child=False))
    assert upgrade_application(migration)["renamed_tables"] == {uid: moved(OLD, NEW)}
    renamed = table_named(NEW)
    assert renamed.uid == uid and renamed.identifier == stored(OLD)  # an identifier never changes
    down = run_migration(migration, operation="downgrade", revision="0001")
    assert down["renamed_tables"] == {uid: moved(NEW, OLD)}
    assert upgrade_application(migration)["ok"] and table_named(NEW).uid == uid


def test_a_drop_and_a_create_in_two_revisions_are_deliberate(api_runtime, without_identifier):
    uid = table_named(OLD).uid
    revise(without_identifier, f"    op.drop_table('{OLD}', schema='{PACKAGE}')", "    pass")
    migration = revise(
        without_identifier,
        f"    op.create_table('{NEW}', sa.Column('id', sa.Integer(), primary_key=True), "
        f"sa.Column('name', sa.String(32)), schema='{PACKAGE}')", "    pass", number="0003",
        models=lambda: write_models(without_identifier, NEW, identifier=None, child=False))
    assert upgrade_application(migration)["ok"]
    assert table_named(OLD) is None and table_named(NEW).uid != uid
    assert not has_table(api_runtime, OLD) and has_table(api_runtime, NEW)


def test_an_identifier_says_that_the_new_table_is_another_one(api_runtime, without_identifier):
    uid = table_named(OLD).uid
    write_models(without_identifier, NEW, identifier="renamed", child=False)
    migration = load()
    author(migration, message="another table")
    assert upgrade_application(load())["ok"]
    assert table_named(OLD).uid == uid and table_named(NEW).uid != uid


def test_a_new_table_with_other_columns_is_no_rename(api_runtime, without_identifier):
    write_models(without_identifier, OLD, identifier=None, child=False)
    models = without_identifier / "src" / PACKAGE / "models.py"
    models.write_text(models.read_text().replace(f"'{OLD}'", f"'{NEW}'").replace(
        "name = Column(String(32))", "amount = Column(Float)"))
    load()
    result = autogenerate()
    assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"


def one_item(name):
    [item] = MetaTable.filter(identifier=f"{PACKAGE}.item")
    assert item.physical_table_name == stored(name)
    assert not MetaTable.filter(physical_table_name=stored(OLD if name == NEW else NEW))
    return item


def has_table(api_runtime, name):
    source = api_runtime.app.state.runtime.data_sources.get(
        UUID(get_runtime_context().data_source["uid"]))
    engine = create_engine(f"sqlite:///{source.connection.path}")
    try:
        return inspect(engine).has_table(stored(name))
    finally:
        engine.dispose()


@pytest.mark.parametrize("upgrade", [
    f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
    f"    op.execute('ALTER TABLE {stored(OLD)} RENAME TO {stored(NEW)}')",
], ids=["rename_table", "sql"])
def test_a_renamed_table_keeps_its_metatable(api_runtime, provider, upgrade):
    before = one_item(OLD)
    child = MetaTable.get(identifier=f"{PACKAGE}.child")
    migration = revise(provider, upgrade, f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')")

    result = upgrade_application(migration)
    assert result["ok"] and result["revision"] == "0002"
    assert result["renamed_tables"] == {before.uid: moved(OLD, NEW)}
    after = one_item(NEW)
    assert after.uid == before.uid
    assert after.table_contract["physical"]["table_name"] == stored(NEW)
    assert after.namespace == PACKAGE
    assert after.description == "Items."
    # The table that references it still resolves it by uid.
    [foreign_key] = MetaTable.get_by_uid(child.uid).table_contract["foreign_keys"]
    assert foreign_key["target_meta_table_uid"] == before.uid
    assert migration.metatable_models[0].get_meta_table_uid() == before.uid

    again = upgrade_application(migration)
    assert again["ok"] and not again["migrated"] and again["renamed_tables"] == {}
    assert one_item(NEW).uid == before.uid


def test_a_downgrade_gives_the_metatable_its_old_name_back(api_runtime, provider):
    uid = one_item(OLD).uid
    migration = revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                       f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')")
    upgrade_application(migration)
    down = run_migration(migration, operation="downgrade", revision="0001")
    assert down["ok"] and down["deleted_count"] == 0
    assert down["renamed_tables"] == {uid: moved(NEW, OLD)}
    assert one_item(OLD).uid == uid
    assert upgrade_application(migration)["renamed_tables"] == {uid: moved(OLD, NEW)}
    assert one_item(NEW).uid == uid


def test_a_rename_the_revisions_do_not_show_fails_before_any_ddl(api_runtime, provider):
    uid = one_item(OLD).uid
    migration = revise(
        provider,
        f"    op.get_bind().exec_driver_sql('ALTER TABLE {stored(OLD)} RENAME TO {stored(NEW)}')",
        "    pass",
    )
    with pytest.raises(ValueError, match=f"renames {PACKAGE}.{OLD} to {PACKAGE}.{NEW}") as raised:
        upgrade_application(migration)
    assert "op.rename_table" in str(raised.value)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and not has_table(api_runtime, NEW)
    assert one_item(OLD).uid == uid
    assert not MetaTable.filter(physical_table_name=stored(NEW))


def test_a_rename_the_models_do_not_follow_fails_before_any_ddl(api_runtime, provider):
    uid = one_item(OLD).uid
    revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')", "    pass")
    write_models(provider, OLD)
    migration = load()
    with pytest.raises(ValueError, match=f"renames {PACKAGE}.{OLD} to {PACKAGE}.{NEW}.*still declares"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert one_item(OLD).uid == uid


def catalog(api_runtime):
    return api_runtime.app.state.runtime.bootstrap.factory()


def attached(api_runtime, uid):
    """Every catalog row that hangs off the MetaTable ``uid``, by table, without the
    rows finalization rewrites from the database (columns, indexes, foreign keys)."""
    from sqlalchemy import or_, select

    from metatables.api.backend.persistence.models import Base
    rewritten = {"meta_table", "meta_table_column", "meta_table_index", "meta_table_foreign_key",
                 "meta_table_search_document", "meta_table_search_vector", "sql_table_policy"}
    found = {}
    with catalog(api_runtime) as session:
        for table in Base.metadata.sorted_tables:
            if table.name in rewritten:
                continue
            columns = [column for column in table.columns
                       if any(key.column.table.name in ("meta_table", "time_index_table")
                              for key in column.foreign_keys)]
            if columns:
                rows = session.execute(select(table).where(or_(*(c == UUID(uid) for c in columns))))
                found[table.name] = sorted(str(tuple(row)) for row in rows)
    return {name: rows for name, rows in found.items() if rows}


def test_what_hangs_off_the_uid_stays_and_the_sql_policy_follows(api_runtime, provider):
    from uuid import uuid4

    from metatables.api.backend.persistence.grants import GrantRepository
    from metatables.api.backend.persistence.models import SQLTablePolicy
    uid = one_item(OLD).uid
    with catalog(api_runtime) as session:  # a reader the table was shared with
        GrantRepository(session).set_table_grant(
            table_uid=UUID(uid), principal_kind="user", principal_uid=uuid4(), role="data_viewer")
        session.commit()
    before = attached(api_runtime, uid)
    assert {"meta_table_grant", "meta_table_label"} <= set(before)
    assert upgrade_application(revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                                      f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')"))["ok"]
    assert attached(api_runtime, uid) == before
    assert one_item(NEW).labels == ["inventory"]
    with catalog(api_runtime) as session:
        assert session.get(SQLTablePolicy, UUID(uid)).table_name == stored(NEW)


def test_a_rename_with_a_new_column_in_the_same_revision(api_runtime, provider):
    uid = one_item(OLD).uid
    migration = revise(
        provider,
        f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')\n"
        f"    op.add_column('{NEW}', sa.Column('weight', sa.Float(), nullable=True), schema='{PACKAGE}')",
        f"    op.drop_column('{NEW}', 'weight', schema='{PACKAGE}')\n    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')",
        models=lambda: write_models(provider, NEW, item_columns="    weight = Column(Float)"),
    )
    assert upgrade_application(migration)["renamed_tables"] == {uid: moved(OLD, NEW)}
    item = one_item(NEW)
    assert item.uid == uid
    assert [column["name"] for column in item.table_contract["columns"]] == ["id", "name", "weight"]


MIDDLE = "middle"


def test_a_rename_chain_in_one_revision(api_runtime, provider):
    uid = one_item(OLD).uid
    migration = revise(
        provider,
        f"    op.rename_table('{OLD}', '{MIDDLE}', schema='{PACKAGE}')\n    op.rename_table('{MIDDLE}', '{NEW}', schema='{PACKAGE}')",
        f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')",
    )
    assert upgrade_application(migration)["renamed_tables"] == {uid: moved(OLD, NEW)}
    assert one_item(NEW).uid == uid and not MetaTable.filter(physical_table_name=stored(MIDDLE))


def test_a_rename_chain_across_revisions_the_catalog_has_not_seen(api_runtime, provider):
    uid = one_item(OLD).uid
    revise(provider, f"    op.rename_table('{OLD}', '{MIDDLE}', schema='{PACKAGE}')",
           f"    op.rename_table('{MIDDLE}', '{OLD}', schema='{PACKAGE}')",
           models=lambda: write_models(provider, MIDDLE))
    migration = revise(provider, f"    op.rename_table('{MIDDLE}', '{NEW}', schema='{PACKAGE}')",
                       f"    op.rename_table('{NEW}', '{MIDDLE}', schema='{PACKAGE}')", number="0003")
    result = upgrade_application(migration)
    assert result["ok"] and result["revision"] == "0003"
    assert result["renamed_tables"] == {uid: moved(OLD, NEW)}
    assert one_item(NEW).uid == uid and not MetaTable.filter(physical_table_name=stored(MIDDLE))


def test_a_drop_and_an_unrelated_create_are_not_a_rename(api_runtime, provider):
    item, child = one_item(OLD).uid, MetaTable.get(identifier=f"{PACKAGE}.child").uid
    other = "other"
    migration = revise(
        provider,
        f"    op.drop_table('child', schema='{PACKAGE}')\n"
        f"    op.create_table('{other}', sa.Column('id', sa.Integer(), primary_key=True), schema='{PACKAGE}')",
        f"    op.drop_table('{other}', schema='{PACKAGE}')",
        models=lambda: write_models(provider, OLD, child=False, extra=f"""

class Other(PlatformManagedMetaTable, Base):
    __tablename__ = '{other}'
    __metatable_identifier__ = '{PACKAGE}.other'
    __metatable_namespace__ = '{PACKAGE}'
    id = Column(Integer, primary_key=True)
"""))
    result = upgrade_application(migration)
    assert result["ok"] and result["renamed_tables"] == {} and result["deleted_count"] == 1
    assert one_item(OLD).uid == item
    assert not MetaTable.filter(uid=child)
    [created] = MetaTable.filter(physical_table_name=stored(other))
    assert created.uid not in (item, child)


def test_a_rename_no_model_follows_fails_before_any_ddl(api_runtime, provider):
    """The models drop the table's model instead of renaming it: without the check the
    MetaTable is deleted as removed while its rows live on under the new name."""
    uid = one_item(OLD).uid
    migration = revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')", "    pass",
                       models=lambda: write_models(provider, "typo", identifier="typo"))
    with pytest.raises(ValueError, match=f"renames {PACKAGE}.{OLD} to {PACKAGE}.{NEW}.*declares no model"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and one_item(OLD).uid == uid


def test_a_rename_to_a_name_an_external_metatable_holds_fails_before_any_ddl(api_runtime, provider):
    from metatables.api.backend.domain.catalog_rules import TableRegistration
    from metatables.api.backend.persistence.catalog import CatalogRepository
    uid = one_item(OLD).uid
    with catalog(api_runtime) as session:
        external = CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=UUID(get_runtime_context().data_source["uid"]), physical_table_name=stored(NEW),
            physical_schema="public", management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active",
            table_contract={"physical": {"schema": "public", "table_name": stored(NEW)},
                            "columns": [{"name": "id", "data_type": "int64"}]},
        )).uid
        session.commit()
    migration = revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                       f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')")
    with pytest.raises(ValueError, match=f"renames {PACKAGE}.{OLD} to {PACKAGE}.{NEW}, which MetaTable {external}"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and one_item_named(OLD).uid == uid


def one_item_named(name):
    [item] = MetaTable.filter(identifier=f"{PACKAGE}.item")
    assert item.physical_table_name == stored(name)
    return item


def test_a_rename_to_a_name_another_provider_reserved_fails_before_any_ddl(
        api_runtime, provider, tmp_path):
    """Only this provider's own reservation gives way; another's is refused at finalization,
    after the rename ran, so the client refuses it first."""
    other = "renamed_rival"
    scaffold_provider(tmp_path, other)
    (tmp_path / "src" / other / "models.py").write_text(f"""
from sqlalchemy import Column, Integer, MetaData
from sqlalchemy.orm import declarative_base
from metatables import PlatformManagedMetaTable
Base = declarative_base(metadata=MetaData())


class Rival(PlatformManagedMetaTable, Base):
    __tablename__ = '{NEW}'
    __metatable_identifier__ = '{other}.rival'
    __metatable_namespace__ = '{PACKAGE}'
    id = Column(Integer, primary_key=True)
""")
    (tmp_path / "src" / other / "migrations" / "registry.py").write_text(
        f"from {other}.models import Rival\ndef metatable_provider_models():\n    return [Rival]\n")
    forget([other])
    author(importlib.import_module(f"{other}.migrations").migration)
    [rival] = MetaTable.filter(physical_table_name=stored(NEW))
    assert rival.provisioning_status == "reserved"
    uid = one_item_named(OLD).uid
    migration = revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                       f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')")
    try:
        with pytest.raises(ValueError, match=f"which MetaTable {rival.uid} already names"):
            upgrade_application(migration)
    finally:
        forget([other])
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and one_item_named(OLD).uid == uid
    assert MetaTable.filter(uid=rival.uid)


def test_a_schema_move_with_a_rename_fails_before_any_ddl(api_runtime, provider):
    uid = one_item(OLD).uid
    migration = revise(
        provider,
        f"    op.execute('ALTER TABLE {OLD} SET SCHEMA archive')\n"
        f"    op.rename_table('{OLD}', '{NEW}', schema='archive')",
        "    pass",
    )
    with pytest.raises(ValueError, match=f"Cannot tell whether .* renames {PACKAGE}.{OLD}.*another schema"):
        upgrade_application(migration)
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert has_table(api_runtime, OLD) and one_item(OLD).uid == uid


def test_a_retry_after_a_failed_finalization_finishes_the_rename(api_runtime, provider, monkeypatch):
    uid = one_item(OLD).uid
    migration = revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                       f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')")
    with monkeypatch.context() as patched:
        patched.setattr(type(migration), "finalize_metatable_catalog",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("down")))
        with pytest.raises(ConnectionError):
            upgrade_application(migration)
    assert has_table(api_runtime, NEW) and not has_table(api_runtime, OLD)
    assert one_item_named(OLD).uid == uid
    result = upgrade_application(load())
    assert result["ok"] and not result["migrated"]
    assert result["renamed_tables"] == {uid: moved(OLD, NEW)}
    assert one_item(NEW).uid == uid


def test_patch_still_owns_the_physical_name(api_runtime, provider):
    """A managed table's contract never names its table; the rename alone moves it."""
    uid = one_item(OLD).uid
    upgrade_application(revise(provider, f"    op.rename_table('{OLD}', '{NEW}', schema='{PACKAGE}')",
                               f"    op.rename_table('{NEW}', '{OLD}', schema='{PACKAGE}')"))
    item = MetaTable.get_by_uid(uid)
    contract = {**item.table_contract}
    for name in (stored(OLD), stored(NEW)):
        with pytest.raises(Exception, match="backend-owned"):
            item.patch(table_contract={**contract, "physical": {"table_name": name}})
    assert MetaTable.get_by_uid(uid).physical_table_name == stored(NEW)


SERIES = "series"
SERIES_MODEL = '''

class Series(PlatformTimeIndexMetaTable, Base):
    __tablename__ = '{name}'
    __metatable_identifier__ = '{package}.series'
    __metatable_namespace__ = '{package}'
    __time_index_name__ = 'time_index'
    __index_names__ = ['time_index', 'symbol']
    __cadence__ = '1d'
    time_index = Column(DateTime(timezone=True), primary_key=True)
    symbol = Column(String(16), primary_key=True)
    close = Column(Float)
'''


def test_a_renamed_time_index_table_keeps_its_updates_and_runs(api_runtime, tmp_path, monkeypatch):
    from metatables.api.backend.persistence.models import TimeIndexTable, UpdateNode, UpdateRun
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    scaffold_provider(tmp_path, PACKAGE)
    write_models(tmp_path, OLD, extra=SERIES_MODEL.format(name=SERIES, package=PACKAGE))
    author(load())
    assert upgrade_application(load())["ok"]
    [series] = MetaTable.filter(identifier=f"{PACKAGE}.series")
    with catalog(api_runtime) as session:
        node = UpdateNode(output_table_uid=UUID(series.uid), update_hash="h")
        session.add(node)
        session.flush()
        run = UpdateRun(update_uid=node.uid)
        session.add(run)
        session.commit()
        node_uid, run_uid = node.uid, run.uid
    renamed = "prices"
    migration = revise(
        tmp_path, f"    op.rename_table('{SERIES}', '{renamed}', schema='{PACKAGE}')",
        f"    op.rename_table('{renamed}', '{SERIES}', schema='{PACKAGE}')",
        models=lambda: write_models(tmp_path, OLD, extra=SERIES_MODEL.format(
            name=renamed, package=PACKAGE)))
    try:
        result = upgrade_application(migration)
        assert result["ok"] and result["renamed_tables"] == {series.uid: moved(SERIES, renamed)}
        [after] = MetaTable.filter(identifier=f"{PACKAGE}.series")
        assert after.uid == series.uid and after.physical_table_name == stored(renamed)
        with catalog(api_runtime) as session:
            assert session.get(TimeIndexTable, UUID(series.uid)).index_names == ["time_index", "symbol"]
            assert session.get(UpdateNode, node_uid).output_table_uid == UUID(series.uid)
            assert session.get(UpdateRun, run_uid).update_uid == node_uid
    finally:
        forget([PACKAGE])
