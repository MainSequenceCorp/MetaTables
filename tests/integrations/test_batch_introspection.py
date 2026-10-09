"""Bounded metadata reads, fresh snapshots and independent table failures."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine.reflection import Inspector

from metatables.api.backend.backends import operations
from metatables.api.backend.backends.adapters import postgresql_introspection as pg
from metatables.api.backend.backends.adapters import sqlite_introspection as sqlite
from metatables.api.backend.backends.contracts import PhysicalIntrospectionError
from metatables.api.backend.integrations.runtime_data_sources import (
    RuntimeDataSource,
    SQLiteConnectionSettings,
)


def test_postgresql_batch_queries_are_per_schema_and_keep_failures_separate(monkeypatch):
    requested = [("public", f"item_{i}") for i in range(10)]
    requested += [("archive", "item_0"), ("public", "missing"), ("public", "hidden")]
    calls, opened, rolled_back = [], [], []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def execute(self, sql, args):
            assert "ANY(%s)" in sql
            calls.append((sql, args))
            self.sql, self.args = sql, args

        def fetchall(self):
            if self.sql == pg._OTHER_SCHEMAS_SQL:
                return [{"_binding_table": "missing", "nspname": "metatables"}]
            schema, names = self.args
            rows = []
            for name in names:
                if name == "missing":
                    continue
                binding = {"_binding_table": name}
                if self.sql == pg._RELATION_SQL:
                    rows.append(dict(binding, column_count=2 if name == "hidden" else 1,
                                     owner_reachable=name != "item_1"))
                elif self.sql == pg._COLUMNS_SQL:
                    rows.append(dict(binding, name="id", data_type="integer", backend_type="int4",
                                     nullable=False, ordinal_position=1))
                elif self.sql == pg._INDEXES_SQL:
                    rows.append(dict(binding, name=f"{schema}_{name}_pk", columns=["id"],
                                     unique=True, method="btree", expression=None))
                elif self.sql == pg._CONSTRAINTS_SQL:
                    rows.append(dict(binding, name=f"{name}_pk", constraint_type="p",
                                     source_columns=["id"]))
            return rows

    @contextmanager
    def connect(*args, **kwargs):
        opened.append(kwargs)
        yield SimpleNamespace(cursor=lambda **_: Cursor(), rollback=lambda: rolled_back.append(True))

    monkeypatch.setattr(pg, "open_postgresql_connection", connect)
    monkeypatch.setattr(pg, "configure_cursor", lambda *_, **__: None)
    source = SimpleNamespace(class_type="postgresql", connection=SimpleNamespace(default_schema="public"))
    snapshots = pg.introspect_postgresql_tables(source=source, physical_tables=requested)
    assert len(opened) == len(rolled_back) == 1
    # Four metadata queries per schema, plus one diagnostic for missing tables.
    assert len(calls) == 9
    assert set(snapshots) == set(requested)
    assert snapshots[("public", "item_0")]["indexes"][0]["name"] == "public_item_0_pk"
    assert snapshots[("archive", "item_0")]["indexes"][0]["name"] == "archive_item_0_pk"
    assert snapshots[("public", "item_1")]["owner_reachable"] is False
    assert snapshots[("public", "hidden")].code == "physical_table_inaccessible"
    assert snapshots[("public", "missing")].other_schemas == ["metatables"]
    assert "_binding_table" not in snapshots[("public", "item_0")]["columns"][0]


def test_failed_batch_retries_tables_in_independent_transactions(monkeypatch):
    calls = []

    class Tables:
        def introspect_many(self, **kwargs):
            calls.append("batch")
            raise PhysicalIntrospectionError("physical_table_introspection_failed")

        def introspect(self, *, physical_schema, physical_table_name):
            calls.append(physical_table_name)
            if physical_table_name == "broken":
                raise PhysicalIntrospectionError("physical_table_inaccessible")
            return {"table_name": physical_table_name}

    monkeypatch.setattr(operations, "backend_for", lambda _: SimpleNamespace(tables=Tables()))
    results = operations.introspect_physical_tables(
        source=object(), physical_tables=[("public", "broken"), ("public", "ok"), ("public", "ok")]
    )
    assert calls == ["batch", "broken", "ok"]
    assert results[("public", "broken")].code == "physical_table_inaccessible"
    assert results[("public", "ok")] == {"table_name": "ok"}


def test_sqlite_batch_reuses_connection_and_refreshes_after_ddl(tmp_path, monkeypatch):
    path = tmp_path / "tables.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY, label TEXT UNIQUE)")
        connection.exec_driver_sql("CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))")
        connection.exec_driver_sql("CREATE INDEX child_parent ON child(parent_id)")
    source = RuntimeDataSource(uuid4(), "sqlite", "AVAILABLE", "read_write", SQLiteConnectionSettings(path))
    opened, closed, bulk = [], [], []

    def new_engine(*args, **kwargs):
        created = create_engine(*args, **kwargs)
        event.listen(created, "connect", lambda *_: opened.append(True))
        event.listen(created, "close", lambda *_: closed.append(True))
        return created

    monkeypatch.setattr(sqlite, "create_engine", new_engine)
    for method in ("columns", "indexes", "pk_constraint", "unique_constraints", "foreign_keys"):
        name = f"get_multi_{method}"
        original = getattr(Inspector, name)

        def reflect(self, _method=method, _original=original, **kwargs):
            bulk.append(_method)
            return _original(self, **kwargs)

        monkeypatch.setattr(Inspector, name, reflect)
    requested = [("public", name) for name in ("parent", "child", "missing")]
    first = operations.introspect_physical_tables(source=source, physical_tables=requested)
    assert len(opened) == len(closed) == 1
    assert sorted(bulk) == sorted(["columns", "indexes", "pk_constraint", "unique_constraints", "foreign_keys"])
    assert first[("public", "missing")].code == "physical_table_not_found"
    assert first[("public", "parent")]["columns"][0]["nullable"] is False
    assert any(c["constraint_type"] == "u" for c in first[("public", "parent")]["constraints"])
    assert any(c.get("target_table_name") == "parent" for c in first[("public", "child")]["constraints"])
    assert first[("public", "child")]["indexes"][0]["name"] == "child_parent"
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE child ADD COLUMN note TEXT")
    second = operations.introspect_physical_tables(source=source, physical_tables=requested)
    assert len(opened) == len(closed) == 2
    assert [c["name"] for c in second[("public", "child")]["columns"]] == ["id", "parent_id", "note"]
    assert [c["name"] for c in first[("public", "child")]["columns"]] == ["id", "parent_id"]
    engine.dispose()


def test_bulk_reflection_falls_back_when_dialect_has_no_bulk_support():
    from metatables.api.backend.backends.batch_inspection import BatchInspector

    calls = []

    class LegacyInspector:
        def get_multi_columns(self, **kwargs):
            calls.append("bulk")
            raise NotImplementedError

        def get_columns(self, name, schema=None):
            calls.append(name)
            return [{"name": name}]

    inspector = BatchInspector(LegacyInspector(), [(None, "first"), (None, "second")])
    assert inspector.get_columns("first") == [{"name": "first"}]
    assert inspector.get_columns("second") == [{"name": "second"}]
    assert calls == ["bulk", "first", "second"]


@pytest.mark.parametrize("dialect", ["mysql", "mssql"])
def test_relational_batch_preserves_unique_indexes_and_foreign_keys(tmp_path, dialect):
    from metatables.api.backend.backends.hosted import MSSQLCatalog, MySQLCatalog
    from metatables.api.backend.backends.relational import RelationalTables

    engine = create_engine(f"sqlite:///{tmp_path / 'reflection.sqlite'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))")
        connection.exec_driver_sql("CREATE UNIQUE INDEX child_unique ON child(parent_id)")
    catalog = MySQLCatalog() if dialect == "mysql" else MSSQLCatalog()
    # Exercise shared reflection/projection with real SQLAlchemy, without a hosted database.
    catalog.physical_schema = lambda source, schema: None
    tables = RelationalTables(SimpleNamespace(
        catalog=catalog, source=object(), descriptor=SimpleNamespace(dialect=dialect)
    ))
    opened = []

    @contextmanager
    def connect(**kwargs):
        opened.append(True)
        with engine.connect() as connection:
            yield connection

    tables.connection = connect
    result = tables.introspect_many(physical_tables=[(None, "parent"), (None, "child"), (None, "missing")])
    assert len(opened) == 1
    assert result[(None, "missing")].code == "physical_table_not_found"
    child = result[(None, "child")]
    assert child["indexes"][0]["unique"]
    assert any(c.get("target_table_name") == "parent" for c in child["constraints"])
    if dialect == "mssql":
        assert any(c["constraint_type"] == "u" for c in child["constraints"])
    engine.dispose()
