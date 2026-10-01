"""Import batching and resource lifetime, using temporary SQLite files only."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from metatables.api.backend.backends.relation_tables import (
    RelationAdapter,
    RelationError,
    RelationInspection,
    SQLiteRelations,
)
from metatables.api.backend.contracts.relation_import import ImportRelations
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.integrations.data_source_provider import LocalDataSourceClient
from metatables.api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)
from metatables.api.backend.operations.import_relations import import_relations
from metatables.api.backend.persistence.database import (
    catalog_session_factory,
    create_catalog_engine,
)
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    MetaTable,
    MetaTableForeignKey,
)


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    source_path = tmp_path / "external.sqlite"
    source_engine = sa.create_engine(f"sqlite:///{source_path}")
    engine = create_catalog_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True)
    Base.metadata.create_all(engine)
    factory = catalog_session_factory(engine)
    actor = TrustedActorFacts(uuid4(), True, frozenset(), True)
    source = RuntimeDataSource(
        uid=uuid4(), class_type="sqlite", status="AVAILABLE", storage_access_mode="read_only",
        connection=SQLiteConnectionSettings(source_path),
    )
    with factory() as session:
        session.add(DataSource(
            uid=source.uid, created_by_user_uid=actor.user_uid, display_name="External",
            class_type="sqlite", configuration={}, storage_access_mode="read_only",
        ))
        session.commit()
    calls = SimpleNamespace(opened=0, disposed=0, discoveries=0, batches=[], probes=[])
    open_reader = SQLiteRelations.open_reader
    discover = RelationAdapter.discover
    inspect_many = RelationAdapter.inspect_many
    validate_reads = RelationAdapter.validate_reads

    def opened(self, resources):
        calls.opened += 1
        reader = open_reader(self, resources)

        @sa.event.listens_for(reader, "engine_disposed")
        def disposed(_):
            calls.disposed += 1

        return reader

    def discovered(self, connection, schema, inspector=None):
        calls.discoveries += 1
        return discover(self, connection, schema, inspector)

    def inspected(self, inspector, schema, names, visible):
        calls.batches.append(list(names))
        return inspect_many(self, inspector, schema, names, visible)

    def probed(self, connection, snapshots):
        calls.probes.append([snapshot["table_name"] for snapshot in snapshots])
        return validate_reads(self, connection, snapshots)

    monkeypatch.setattr(SQLiteRelations, "open_reader", opened)
    monkeypatch.setattr(RelationAdapter, "discover", discovered)
    monkeypatch.setattr(RelationAdapter, "inspect_many", inspected)
    monkeypatch.setattr(RelationAdapter, "validate_reads", probed)

    def run(**kwargs):
        command = ImportRelations(data_source_uid=source.uid, **kwargs)
        with factory() as session:
            return import_relations(session, LocalDataSourceClient({source.uid: source}), actor, command)

    try:
        yield SimpleNamespace(engine=source_engine, factory=factory, run=run, calls=calls)
    finally:
        source_engine.dispose()
        engine.dispose()


def create_tables(engine, count):
    metadata = sa.MetaData()
    names = [f"selected_{index:03}" for index in range(count)]
    for name in names:
        sa.Table(name, metadata, sa.Column("id", sa.Integer, primary_key=True))
    metadata.create_all(engine)
    return names


def test_full_selection_uses_two_connections_and_two_metadata_batches(catalog):
    names = create_tables(catalog.engine, 200)
    result = catalog.run(relation_names=names, follow_foreign_keys=False, dry_run=False)
    assert result["committed"] and result["ok"]
    assert result["counts"]["created"] == 200
    assert catalog.calls.opened == catalog.calls.disposed == 2
    assert catalog.calls.discoveries == 2  # planning and fresh pre-publication check
    assert catalog.calls.batches == [names, names]
    assert catalog.calls.probes == [names]  # one query; none during the recheck
    with catalog.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == 200


def test_metadata_preview_checks_view_access_without_evaluating_rows(catalog):
    with catalog.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE records (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO records VALUES (1)")
        connection.exec_driver_sql(
            "CREATE VIEW expensive_view AS SELECT id FROM records "
            "WHERE abs(-9223372036854775808) = 1"
        )
    with catalog.engine.connect() as connection, pytest.raises(sa.exc.OperationalError):
        connection.exec_driver_sql("SELECT * FROM expensive_view LIMIT 1").all()
    result = catalog.run(relation_names=["records", "expensive_view"])
    assert result["ok"] and not result["committed"], result
    assert result["counts"]["would_create"] == 2
    assert catalog.calls.opened == catalog.calls.disposed == 1
    assert catalog.calls.discoveries == 1


def test_foreign_key_expansion_reuses_discovery_and_connection(catalog):
    with catalog.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql(
            "CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))"
        )
    result = catalog.run(relation_names=["child"], dry_run=False)
    assert result["committed"] and result["counts"]["created"] == 2
    assert catalog.calls.opened == catalog.calls.disposed == 2
    assert catalog.calls.discoveries == 2
    assert catalog.calls.batches == [["child"], ["parent"], ["child", "parent"]]
    with catalog.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTableForeignKey)) == 1


def test_denied_relation_is_isolated_without_losing_readable_relations(catalog, monkeypatch):
    import sqlite3

    names = create_tables(catalog.engine, 3)
    configure = SQLiteRelations.configure

    def restrict(self, connection, context):
        configure(self, connection, context)

        def authorize(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ and table == names[1]:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.connection.driver_connection.set_authorizer(authorize)

    monkeypatch.setattr(SQLiteRelations, "configure", restrict)
    result = catalog.run(relation_names=names, strict=False, dry_run=False)
    assert result["committed"] and not result["ok"]
    assert result["counts"]["created"] == 2
    failed = next(item for item in result["relations"] if item["name"] == names[1])
    assert failed["error"] == "relation_access_failed"
    assert catalog.calls.opened == catalog.calls.disposed == 2
    with catalog.factory() as session:
        assert set(session.scalars(sa.select(MetaTable.physical_table_name))) == {names[0], names[2]}


def test_schema_change_before_publication_still_rejects_the_batch(catalog, monkeypatch):
    names = create_tables(catalog.engine, 2)
    inspect = RelationInspection.inspect
    changed = False

    def inspect_then_change(self, *args, **kwargs):
        nonlocal changed
        result = inspect(self, *args, **kwargs)
        if not changed:
            changed = True
            with catalog.engine.begin() as connection:
                connection.exec_driver_sql("ALTER TABLE selected_000 ADD COLUMN extra TEXT")
        return result

    monkeypatch.setattr(RelationInspection, "inspect", inspect_then_change)
    with pytest.raises(RelationError, match="relation_changed_during_import"):
        catalog.run(relation_names=names, dry_run=False)
    assert catalog.calls.opened == catalog.calls.disposed == 2
    with catalog.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == 0


@pytest.mark.parametrize("strict", [True, False])
def test_unsupported_relation_does_not_lose_other_batch_results(catalog, strict):
    with catalog.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE records (id INTEGER PRIMARY KEY)")
        # SQLite cannot reflect a declared type for this computed view column.
        connection.exec_driver_sql("CREATE VIEW unsupported AS SELECT id + 1 AS value FROM records")
    result = catalog.run(relation_names=["records", "unsupported"], strict=strict, dry_run=False)
    assert not result["ok"]
    assert result["committed"] is not strict
    failed = next(item for item in result["relations"] if item["name"] == "unsupported")
    assert failed["status"] == "failed" and failed["error"] == "unsupported_physical_type"
    with catalog.factory() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(MetaTable)) == (0 if strict else 1)
