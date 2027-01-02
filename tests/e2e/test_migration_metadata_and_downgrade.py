"""Public migration regressions for authored metadata and SQLite batch removal."""

import importlib
from copy import deepcopy
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Column, ForeignKey, Integer, event, inspect
from sqlalchemy.orm import Session

from metatables import MetaTable, PlatformManagedMetaTable, upgrade_application
from metatables.api.backend.backends.sqlite_access import SQLiteAccess
from metatables.api.backend.persistence.models import SQLTablePolicy
from metatables.migrations.runner import run_migration
from tests.e2e.test_application_owned_migrations import author, providers
from tests.e2e.test_sqlite_runtime import api_runtime


def capture_writes(engine):
    statements = []

    def record(_connection, _cursor, sql, _parameters, _context, _executemany):
        if sql.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    return statements, record


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_public_upgrade_refreshes_authored_metadata_at_head_and_then_writes_nothing(
    api_runtime, providers, monkeypatch
):
    migration = providers[0]
    model = migration.metatable_models[0]
    monkeypatch.setattr(model, "__metatable_description__", "Original table meaning")
    monkeypatch.setattr(model, "__metatable_labels__", ["original"])
    monkeypatch.setitem(model.__table__.c.id.info, "description", "Original column meaning")
    monkeypatch.setitem(model.__table__.c.id.info, "label", "Original label")
    author(migration)
    upgrade_application(migration)
    original = MetaTable.get(identifier=model.__metatable_identifier__)
    original_contract = deepcopy(original.table_contract)
    monkeypatch.setattr(model, "__metatable_description__", "Changed table meaning")
    monkeypatch.setattr(model, "__metatable_labels__", ["changed"])
    monkeypatch.setitem(model.__table__.c.id.info, "description", "Changed column meaning")
    monkeypatch.setitem(model.__table__.c.id.info, "label", "Changed label")
    monkeypatch.setitem(model.__table__.c.id.info, "logical_name", "authored_id")
    result = upgrade_application(migration)
    assert result["ok"] and result["revision"] == "0001" and not result["migrated"]
    fresh = MetaTable.get_by_uid(original.uid)
    assert fresh.uid == original.uid
    assert fresh.description == "Changed table meaning" and fresh.labels == ["changed"]
    column = fresh.columns[0]
    assert (column.description, column.label, column.logical_name) == (
        "Changed column meaning", "Changed label", "authored_id"
    )
    assert fresh.table_contract["physical"] == original_contract["physical"]
    assert fresh.table_contract["indexes"] == original_contract["indexes"]
    engine = api_runtime.app.state.runtime.bootstrap.engine
    statements, record = capture_writes(engine)
    finalize, requests = MetaTable.finalize_managed, []

    def recorded(request, **kwargs):
        requests.append(request)
        return finalize(request, **kwargs)

    monkeypatch.setattr(MetaTable, "finalize_managed", recorded)
    try:
        assert upgrade_application(migration)["ok"]
        assert statements == []
        assert all(not request.authored_metadata for request in requests)
        # As in registration, empty/absent metadata preserves existing meaning.
        monkeypatch.setattr(model, "__metatable_description__", None)
        monkeypatch.setattr(model, "__metatable_labels__", [])
        model.__table__.c.id.info.clear()
        assert upgrade_application(migration)["ok"]
        assert statements == []
        assert all(not request.authored_metadata for request in requests)
        assert MetaTable.get_by_uid(original.uid).description == "Changed table meaning"
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_sqlite_downgrade_removes_later_batch_tables_and_recovers_at_head(
    api_runtime, providers, monkeypatch
):
    migration = providers[0]
    base = migration.metatable_models[0].__bases__[-1]

    def add_table(number):
        model = type(f"Extra{number}", (PlatformManagedMetaTable, base), {
            "__tablename__": f"extra_{number}",
            "__metatable_identifier__": f"client_ledger.extra_{number}",
            "__metatable_namespace__": "client_ledger",
            "id": Column(Integer, primary_key=True),
            "parent_id": Column(Integer, ForeignKey("client_ledger.item.id", ondelete="CASCADE")),
        })
        migration.metatable_models = [*migration.metatable_models, model]
        return model

    for number in range(8):
        add_table(number)
    author(migration)
    upgrade_application(migration)
    dropped = [add_table(8), add_table(9)]
    author(migration, message="add later batch tables", autogenerate=False)
    directory = Path(importlib.import_module("client_ledger.migrations").__file__).parent
    revision = next(directory.rglob("0002_*.py"))
    script = revision.read_text()
    creates = "\n".join(f"    op.create_table('{model.__tablename__}', sa.Column('id', sa.Integer(), primary_key=True), sa.Column('parent_id', sa.Integer(), sa.ForeignKey('client_ledger.item.id', ondelete='CASCADE')), schema='client_ledger')"
                        for model in dropped)
    drops = "\n".join(f"    op.drop_table('{model.__tablename__}', schema='client_ledger')" for model in reversed(dropped))
    revision.write_text(script.replace("    pass", creates, 1).replace("    pass", drops, 1))
    upgrade_application(migration)
    removed_uids = {model.get_meta_table_uid() for model in dropped}
    survivor = MetaTable.get(identifier="client_ledger.item")
    finalize, batches = MetaTable.finalize_managed, []
    policy_scope, scopes = SQLiteAccess.policy_scope, []

    def recorded_scope(access, session, tables):
        result = policy_scope(access, session, tables)
        scopes.append(result)
        return result

    monkeypatch.setattr(SQLiteAccess, "policy_scope", recorded_scope)

    def recorded(request, **kwargs):
        batches.append(request)
        return finalize(request, **kwargs)

    monkeypatch.setattr(MetaTable, "finalize_managed", recorded)
    result = run_migration(migration, operation="downgrade", revision="0001")
    assert result["ok"] and result["revision"] == "0001" and result["deleted_count"] == 2
    assert len(batches) == 2 and len(batches[0].meta_table_uids) == 10
    # Dropped tables go right after the root, before the ones that remain (MetaTables #109).
    assert set(batches[0].meta_table_uids[1:3]) == removed_uids
    assert set(batches[0].removed_meta_table_uids) == removed_uids
    assert not batches[1].removed_meta_table_uids
    assert scopes and all(scope is not None for scope in scopes)
    engine = api_runtime.app.state.runtime.bootstrap.engine
    for model in dropped:
        assert not inspect(engine).has_table(f"client_ledger__{model.__tablename__}")
        assert not MetaTable.filter(identifier=model.__metatable_identifier__)
    with Session(engine) as session:
        assert all(session.get(SQLTablePolicy, UUID(uid)) is None for uid in removed_uids)
        parent = session.get(SQLTablePolicy, UUID(survivor.uid))
        assert parent is not None
        assert {target["table"] for target in parent.cascade_targets} == {
            f"client_ledger__extra_{number}" for number in range(8)
        }
    assert MetaTable.get_by_uid(survivor.uid).alembic_revision == "0001"
    assert run_migration(migration, operation="current")["revisions"] == ["0001"]
    assert upgrade_application(migration)["revision"] == "0002"
    assert all(MetaTable.get(identifier=model.__metatable_identifier__).provisioning_status == "active"
               for model in dropped)
    statements, record = capture_writes(engine)
    try:
        assert upgrade_application(migration)["ok"]
        assert statements == []
    finally:
        event.remove(engine, "before_cursor_execute", record)
