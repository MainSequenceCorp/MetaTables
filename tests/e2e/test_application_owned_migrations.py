"""Application code runs in the client, with real HTTP and disposable SQLite."""

import importlib
import sys
import threading
from uuid import UUID

import pytest
from sqlalchemy import Column, String, create_engine, inspect, text
from typer.testing import CliRunner

from metatables.cli.app import app
from metatables.migrations.runner import run_migration
from metatables.migrations.scaffold import scaffold_migration_package
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime


def scaffold_provider(root, name, *, models=1):
    """An application package ``name`` whose provider has ``models`` tables."""
    scaffold = scaffold_migration_package(
        code_repository_root=root,
        package=name,
        module=f"{name}.migrations",
        namespace=name,
        metadata_ref=f"{name}.models:Base.metadata",
        alembic_version_schema=None,
        alembic_version_table_name=f"{name}_version",
        alembic_version_identifier=f"{name}.version",
    )
    (scaffold.root.parent / "__init__.py").touch()
    classes = [f"Item{suffix}" for suffix in ["", *map(str, range(1, models))]]
    (scaffold.root.parent / "models.py").write_text("""
from sqlalchemy import MetaData, Integer, Column
from sqlalchemy.orm import declarative_base
from metatables import PlatformManagedMetaTable
Base = declarative_base(metadata=MetaData())
""" + "".join(f"""
class {cls}(PlatformManagedMetaTable, Base):
    __tablename__ = '{name}_{cls.lower()}'
    __metatable_identifier__ = '{name}.{cls.lower()}'
    __metatable_namespace__ = '{name}'
    id = Column(Integer, primary_key=True)
""" for cls in classes))
    (scaffold.root / "registry.py").write_text(
        f"from {name}.models import {', '.join(classes)}\n"
        f"def metatable_provider_models():\n    return [{', '.join(classes)}]\n"
    )


def forget(names):
    """Drop imported application packages, as a new process would not have them."""
    for module in list(sys.modules):
        if any(module == name or module.startswith(name + ".") for name in names):
            sys.modules.pop(module)


@pytest.fixture
def providers(tmp_path, monkeypatch):
    providers = []
    names = ("client_ledger", "client_inventory")
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    for name in names:
        scaffold_provider(tmp_path, name)
        providers.append(importlib.import_module(f"{name}.migrations").migration)
    yield providers
    forget(names)


def author(provider, *, message="initial", autogenerate=True):
    result = CliRunner().invoke(
        app,
        [
            "migrations",
            "revision",
            "--provider",
            f"{provider.package}.migrations:migration",
            "--message",
            message,
            "--autogenerate" if autogenerate else "--no-autogenerate",
        ],
    )
    assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_two_client_only_providers_evolve_downgrade_and_preserve_system_history(
    api_runtime, providers, monkeypatch
):
    from metatables import MetaTable
    from metatables.client.runtime_context import get_runtime_context
    from metatables.migrations import load_alembic_metatable_migration_provider

    client_thread = threading.get_ident()

    def load(*args, **kwargs):
        assert threading.get_ident() == client_thread, "The API must never load application code"
        return load_alembic_metatable_migration_provider(*args, **kwargs)

    monkeypatch.setattr("metatables.migrations.load_alembic_metatable_migration_provider", load)
    context = get_runtime_context()
    source = api_runtime.app.state.runtime.data_sources.get(UUID(context.data_source["uid"]))
    engine = create_engine(f"sqlite:///{source.connection.path}")
    try:
        with engine.connect() as connection:
            system_before = connection.execute(
                text("SELECT version_num FROM metatables_catalog_version")
            ).all()
        for migration in providers:
            author(migration)
            first = run_migration(f"{migration.package}.migrations:migration")
            assert first["revision"] == "0001" and first["migrated"]
            assert run_migration(migration)["migrated"] is False
        ledger, inventory = providers
        ledger.target_metadata.tables["client_ledger_item"].append_column(
            Column("note", String(32))
        )
        author(ledger, message="add note")
        assert run_migration(ledger)["revision"] == "0002"
        assert {c["name"] for c in inspect(engine).get_columns("client_ledger_item")} == {
            "id",
            "note",
        }
        assert run_migration(ledger, operation="current")["revisions"] == ["0002"]
        assert run_migration(ledger, operation="downgrade", revision="0001")["revision"] == "0001"
        assert {c["name"] for c in inspect(engine).get_columns("client_ledger_item")} == {"id"}
        base = run_migration(ledger, operation="downgrade", revision="base")
        assert base["revision"] is None and base["deleted_count"] == 1
        assert not inspect(engine).has_table("client_ledger_item")
        assert inspect(engine).has_table("client_inventory_item")
        assert run_migration(inventory, operation="current")["revisions"] == ["0001"]
        root = MetaTable.get(identifier="client_ledger.version")
        assert root.alembic_revision is None
        assert run_migration(ledger)["revision"] == "0002"
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT version_num FROM metatables_catalog_version")).all()
                == system_before
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_unchanged_upgrade_has_no_metadata_writes_and_refreshes_security(
    api_runtime, providers, monkeypatch
):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from metatables import MetaTable
    from metatables.api.backend.backends.sqlite_access import SQLiteAccess
    from metatables.api.backend.persistence.models import SQLTablePolicy

    migration = providers[0]
    author(migration)
    run_migration(migration)
    uid = UUID(MetaTable.get(identifier="client_ledger.item").uid)
    engine = api_runtime.app.state.runtime.bootstrap.engine
    statements, validated = [], []
    validate = SQLiteAccess.validate_table

    def fresh_validate(access, connection, table):
        validated.append(table.uid)
        return validate(access, connection, table)

    def record(_connection, _cursor, sql, _parameters, _context, _executemany):
        if sql.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            statements.append(sql)

    monkeypatch.setattr(SQLiteAccess, "validate_table", fresh_validate)
    event.listen(engine, "before_cursor_execute", record)
    try:
        result = run_migration(migration)
        assert result["ok"] and not result["migrated"]
        assert uid in validated
        assert statements == []
        # A trigger changes write safety without changing the table contract.
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TRIGGER observed_trigger AFTER INSERT ON client_ledger_item "
                                       "BEGIN SELECT 1; END")
        run_migration(migration)
        with Session(engine) as session:
            assert session.get(SQLTablePolicy, uid).writable is False
        assert not any("meta_table " in sql.lower() or "meta_table_column" in sql.lower()
                       or "meta_table_index" in sql.lower() or "meta_table_foreign_key" in sql.lower()
                       for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_runtime_context_lookups_do_not_grow_with_unbound_models(
    api_runtime, tmp_path, monkeypatch
):
    # A migration Job imports unbound models; it asks the API for their DataSource
    # once, however many models the provider has, and an already-current run makes
    # the same requests for one model as for five (MetaTables #63).
    import re
    from collections import Counter

    import requests

    send, requested = requests.Session.request, []

    def counted(self, method, url, *args, **kwargs):
        path = str(url).split("?")[0].rstrip("/")
        requested.append(f"{method} {re.sub(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}', '{uid}', path)}")
        return send(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", counted)
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    names, counts = ("narrow_ledger", "wide_ledger"), {}
    try:
        for name, models in zip(names, (1, 5), strict=True):
            scaffold_provider(tmp_path, name, models=models)
            author(importlib.import_module(f"{name}.migrations").migration)
            for run in ("first", "repeat"):
                forget([name])
                requested.clear()
                result = run_migration(f"{name}.migrations:migration")
                assert result["ok"] and result["migrated"] is (run == "first")
                assert len(result["meta_table_uids"]) == models
                counts[name, run] = Counter(requested)
    finally:
        forget(names)
    for key, made in counts.items():
        assert sum(n for request, n in made.items() if request.endswith("/runtime-context")) == 1, key
    assert counts["narrow_ledger", "repeat"] == counts["wide_ledger", "repeat"]


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_explicit_binding_must_match_the_source_of_unbound_models(
    api_runtime, tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    try:
        scaffold_provider(tmp_path, "mixed_ledger", models=2)
        author(importlib.import_module("mixed_ledger.migrations").migration)
        forget(["mixed_ledger"])
        migration = importlib.import_module("mixed_ledger.migrations").migration
        unbound, bound = migration.metatable_models
        assert unbound.__metatable_data_source_uid__ is None
        bound.__metatable_data_source_uid__ = "00000000-0000-0000-0000-000000000001"
        with pytest.raises(ValueError, match="must share one data source uid"):
            run_migration(migration)
    finally:
        forget(["mixed_ledger"])


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_failed_finalization_can_be_retried_without_reapplying_ddl(
    api_runtime, providers, monkeypatch
):
    migration = providers[0]
    author(migration)
    with monkeypatch.context() as failure:
        failure.setattr(
            "metatables.migrations.AlembicMetaTableMigration.finalize_metatable_catalog",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("finalization unavailable")),
        )
        with pytest.raises(RuntimeError, match="finalization unavailable"):
            run_migration(migration)
    assert not api_runtime.app.state.runtime_control.migrations
    result = run_migration(migration)
    assert not result["migrated"] and result["ok"]


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_finalization_runs_in_batches_with_the_version_table_first(
    api_runtime, providers, monkeypatch
):
    from metatables import MetaTable

    migration = providers[0]
    author(migration)
    finalize, batches = MetaTable.finalize_managed, []

    def recorded(request, **kwargs):
        batches.append(list(request.meta_table_uids))
        return finalize(request, **kwargs)

    monkeypatch.setattr("metatables.migrations.FINALIZE_BATCH_SIZE", 1)
    monkeypatch.setattr(MetaTable, "finalize_managed", recorded)
    result = run_migration(migration)
    assert result["ok"] and result["revision"] == "0001"
    root = MetaTable.get(identifier="client_ledger.version")
    item = MetaTable.get(identifier="client_ledger.item")
    assert batches == [[str(root.uid)], [str(item.uid)]]
    assert {root.provisioning_status, item.provisioning_status} == {"active"}


def test_batched_finalization_sends_every_batch_and_merges_the_results(monkeypatch):
    from metatables.migrations import _finalize_in_batches
    from metatables.models.payloads import ManagedMetaTableFinalizeResponse

    monkeypatch.setattr("metatables.migrations.FINALIZE_BATCH_SIZE", 2)
    sent, statuses = [], []

    def finalize(batch):
        sent.append(batch)
        failed = int("u2" in batch)
        return ManagedMetaTableFinalizeResponse(
            ok=not failed, finalized_count=len(batch) - failed, active_count=len(batch) - failed,
            reserved_count=0, failed_count=failed, deleted_count=0, tables=[],
        )

    merged = _finalize_in_batches([f"u{i}" for i in range(5)], finalize, on_status=statuses.append)
    assert sent == [["u0", "u1"], ["u2", "u3"], ["u4"]]
    assert (merged.ok, merged.finalized_count, merged.failed_count) == (False, 4, 1)
    assert statuses[0] == "Finalizing MetaTables 1-2 of 5."


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_current_revision_still_refreshes_physical_shape_and_rejects_missing_tables(
    api_runtime, providers, caplog
):
    from metatables import MetaTable
    from metatables.client.runtime_context import get_runtime_context
    from metatables.migrations import AlembicProviderPhysicalStateError

    migration = providers[0]
    author(migration)
    run_migration(migration)
    source = api_runtime.app.state.runtime.data_sources.get(UUID(get_runtime_context().data_source["uid"]))
    engine = create_engine(f"sqlite:///{source.connection.path}")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE client_ledger_item ADD COLUMN observed_note TEXT")
        caplog.set_level("INFO", logger="metatables.migrations.runner")
        result = run_migration(migration)
        assert result["ok"] and not result["migrated"]
        item = MetaTable.get(identifier="client_ledger.item")
        assert "observed_note" in {c["name"] for c in item.table_contract["columns"]}
        for phase in ("preparation", "table presence before Alembic", "Alembic execution",
                      "table presence after Alembic", "catalog finalization"):
            assert f"{phase} took" in caplog.text
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE client_ledger_item")
        # Scoped policy reflection lets the route return the precise missing-table
        # failure without deleting the unexpectedly missing binding.
        with pytest.raises(AlembicProviderPhysicalStateError, match="physical_table_missing"):
            run_migration(migration)
        assert MetaTable.get(identifier="client_ledger.item").uid == item.uid
    finally:
        engine.dispose()


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
@pytest.mark.parametrize("kind", ["table", "view"])
def test_unversioned_storage_still_blocks_migration(api_runtime, providers, kind):
    from metatables.client.runtime_context import get_runtime_context

    migration = providers[0]
    author(migration)
    source = api_runtime.app.state.runtime.data_sources.get(UUID(get_runtime_context().data_source["uid"]))
    engine = create_engine(f"sqlite:///{source.connection.path}")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE client_ledger_item (id INTEGER)" if kind == "table"
                else "CREATE VIEW client_ledger_item AS SELECT 1 AS id"
            )
        with pytest.raises(RuntimeError, match="Unversioned application tables exist"):
            run_migration(migration)
        assert run_migration(migration, operation="current")["revisions"] == []
    finally:
        engine.dispose()


def test_presence_inventory_is_per_schema_and_fresh_after_ddl(tmp_path):
    from types import SimpleNamespace

    from sqlalchemy import MetaData, Table, event

    from metatables.migrations.runner import _model_presence

    engine = create_engine(f"sqlite:///{tmp_path / 'inventory.sqlite'}")
    models = [type(f"Model{i}", (), {"__table__": Table(f"item_{i}", MetaData())}) for i in range(12)]
    migration = SimpleNamespace(metatable_models=models)
    config = SimpleNamespace(attributes={})
    statements = []
    with engine.connect() as connection:
        for i in range(12):
            connection.exec_driver_sql(f"CREATE TABLE item_{i} (id INTEGER)")
        connection.commit()
        event.listen(connection, "before_cursor_execute", lambda c, cur, sql, *args: statements.append(sql))
        assert all(_model_presence(connection, migration, config).values())
        assert len(statements) == 1
        connection.exec_driver_sql("DROP TABLE item_0")
        connection.commit()
        assert _model_presence(connection, migration, config)[models[0]] is False
        # Preserve has_table's view/temp-table semantics for unversioned storage.
        connection.exec_driver_sql("CREATE VIEW item_0 AS SELECT id FROM item_1")
        connection.commit()
        assert _model_presence(connection, migration, config)[models[0]] is True
        connection.exec_driver_sql("DROP VIEW item_0")
        connection.exec_driver_sql("CREATE TEMP TABLE item_0 (id INTEGER)")
        connection.commit()
        assert _model_presence(connection, migration, config)[models[0]] is True
    engine.dispose()


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_ddl_failure_does_not_finalize_catalog(api_runtime, providers, monkeypatch):
    from pathlib import Path

    from sqlalchemy.exc import OperationalError

    migration = providers[0]
    author(migration)
    directory = Path(importlib.import_module("client_ledger.migrations").__file__).parent
    revision = next(directory.rglob("0001_*.py"))
    original = revision.read_text()
    revision.write_text(original.replace("def downgrade()", '    op.execute("INSERT INTO missing_table VALUES (1)")\n\n\ndef downgrade()'))
    with monkeypatch.context() as failure:
        failure.setattr(
            "metatables.migrations.AlembicMetaTableMigration.finalize_metatable_catalog",
            lambda *a, **kw: pytest.fail("Failed DDL must not be finalized"),
        )
        with pytest.raises(OperationalError, match="missing_table"):
            run_migration(migration)
    assert not api_runtime.app.state.runtime_control.migrations
    assert run_migration(migration, operation="current")["revisions"] == []
    revision.write_text(original)
    assert run_migration(migration)["migrated"]


def test_offline_and_explicit_url_authoring_do_not_require_api(providers, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "metatables.client.runtime_context.get_runtime_context",
        lambda: pytest.fail("Authoring must not require an API"),
    )
    migration = providers[0]
    author(migration, autogenerate=False)
    other = providers[1]
    result = CliRunner().invoke(
        app,
        [
            "migrations",
            "revision",
            "--provider",
            f"{other.package}.migrations:migration",
            "--sqlalchemy-url",
            f"sqlite:///{tmp_path / 'authoring.sqlite'}",
        ],
    )
    assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_connection_checks_provider_identity_and_all_catalog_writers(api_runtime, providers, monkeypatch):
    import requests

    from metatables import MetaTable
    from metatables.api.backend.persistence.grants import GrantRepository
    from metatables.api.backend.persistence.models import MetaTableGrant, NamespaceGrant

    migration = providers[0]
    author(migration)
    run_migration(migration)
    root = MetaTable.get(identifier="client_ledger.version")
    table = MetaTable.get(identifier="client_ledger.item")
    url = f"{api_runtime.url}/meta-tables/{root.uid}/migration-connection/"
    headers = {"X-MetaTables-Local-Token": api_runtime.token}
    mismatch = requests.post(
        url, headers=headers, json={"migration_provider_key": "wrong:provider"}, timeout=5
    )
    assert mismatch.status_code == 409 and "uri" not in mismatch.json()
    runtime = api_runtime.app.state.runtime
    with runtime.bootstrap.factory() as session:
        for grant in [*session.query(MetaTableGrant).filter_by(meta_table_uid=UUID(table.uid)),
                      *session.query(NamespaceGrant).all()]:
            grant.access_level = "data_viewer"
        # The root stays migratable, so the refusal comes from the other catalog table.
        GrantRepository(session).set_table_grant(table_uid=UUID(root.uid), principal_kind="user",
                                                 principal_uid=runtime.identity.user_uid, role="editor")
        session.commit()
    # As an ordinary person: admins hold every action (ADR 0024).
    monkeypatch.setattr("metatables.api.app.auth.boundary.local_operator_is_admin", lambda state: False)
    runtime.actor_facts_cache.seed(runtime.identity.user_uid, (frozenset(), False), expires_at=float("inf"))
    denied = requests.post(url, headers=headers, json={}, timeout=5)
    assert denied.status_code == 403 and "uri" not in denied.json()


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_removed_models_are_reconciled_from_provider_catalog(api_runtime, providers):
    from pathlib import Path

    from metatables import MetaTable

    migration = providers[0]
    author(migration)
    run_migration(migration)
    author(migration, message="remove item", autogenerate=False)
    directory = Path(importlib.import_module("client_ledger.migrations").__file__).parent
    revision = next(directory.rglob("0002_*.py"))
    revision.write_text(
        revision.read_text().replace("    pass", '    op.drop_table("client_ledger_item")', 1)
    )
    migration.metatable_models = []
    migration.target_metadata.clear()
    result = run_migration(migration)
    assert result["revision"] == "0002" and result["deleted_count"] == 1
    assert MetaTable.filter(identifier="client_ledger.item") == []
