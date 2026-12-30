"""Compiled-SQL writes keep time-index statistics (MetaTables #117, ADR 0026).

An application migrates a time-index table of values per symbol and an ordinary table.
Statement lists and single operations insert, update and delete its rows; after each,
the table's stored statistics describe its rows, as after a chunk insert. On the local
runtime the rebuild shares the request's SQLite transaction. The PostgreSQL case runs
only with the disposable cluster of `scripts/test_postgresql.py`.
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timezone

import pytest
import requests
from sqlalchemy import MetaData, delete, insert, select, update

from metatables import MetaTable
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement, compile_sqlalchemy_statements
from metatables.migrations.scaffold import scaffold_migration_package
from tests.e2e.test_application_owned_migrations import author, forget
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "stat_app"
MODELS = '''
from datetime import datetime
from sqlalchemy import DateTime, Float, Integer, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from metatables import PlatformManagedMetaTable, PlatformTimeIndexMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Price(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "stat_app_price"
    __metatable_identifier__ = "stat_app.price"
    __metatable_namespace__ = "stat_app"
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "symbol"]
    time_index: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    symbol: Mapped[str] = mapped_column(String(12), nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)


class Note(PlatformManagedMetaTable, Base):
    __tablename__ = "stat_app_note"
    __metatable_identifier__ = "stat_app.note"
    __metatable_namespace__ = "stat_app"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    text: Mapped[str] = mapped_column(String(40), nullable=False)
'''
DAY = [datetime(2026, 1, day, tzinfo=timezone.utc) for day in range(1, 8)]


@pytest.fixture
def application(tmp_path, monkeypatch):
    scaffold = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations", namespace=PACKAGE,
        metadata_ref=f"{PACKAGE}.models:Base.metadata", alembic_version_schema=None,
        alembic_version_table_name=f"{PACKAGE}_version", alembic_version_identifier=f"{PACKAGE}.version",
    )
    (scaffold.root.parent / "__init__.py").touch()
    (tmp_path / "src" / PACKAGE / "models.py").write_text(MODELS)
    (scaffold.root / "registry.py").write_text(
        f"from {PACKAGE}.models import Note, Price\n"
        "def metatable_provider_models():\n    return [Price, Note]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


def moments(tree):
    """Parsed timestamps of a statistics tree, whatever offset spelling the engine used."""
    if isinstance(tree, dict):
        return {key: moments(value) for key, value in tree.items()}
    return None if tree is None else datetime.fromisoformat(tree)


@pytest.mark.parametrize("api_runtime", ["sqlite", "postgresql"], indirect=True)
def test_compiled_writes_rebuild_the_statistics_of_the_time_index_tables_they_change(
    api_runtime, application, monkeypatch
):
    from metatables.api.backend.backends.adapters import postgresql_time_index_stats
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]
    physical = MetaData()
    price, note = (model.__table__.to_metadata(physical, schema=None) for model in (models.Price, models.Note))
    uid = str(MetaTable.get(identifier="stat_app.price").uid)

    def write(statement, operation="insert"):
        return MetaTable.execute_operation(compile_sqlalchemy_statement(statement, operation=operation))

    def stored():
        response = requests.get(f"{api_runtime.url}/time-index-meta-tables/{uid}/get-stats/",
                                headers=api_runtime.headers(), timeout=10)
        assert response.status_code == 200, response.text
        return moments(response.json()["multi_index_stats"])

    def rows(symbol):
        return [{"time_index": moment, "symbol": symbol, "value": 1.0} for moment in DAY[:3]]

    # A table that keeps no statistics has nothing to rebuild and is left out.
    result = write(insert(price).values(rows("A") + rows("B")))
    assert result["index_statistics"] == {}
    assert stored() is None
    # An updater's refresh merges the maxima in; from here the table keeps statistics.
    refreshed = requests.get(f"{api_runtime.url}/time-index-table-updates/{uid}/set-last-update-index-time/",
                             headers=api_runtime.headers(), timeout=10)
    assert refreshed.status_code == 200, refreshed.text
    assert set(stored()["index_progress"]) == {"A", "B"}

    # A statement list deletes every row of B: B leaves the statistics (the issue).
    result = MetaTable.execute_transaction(compile_sqlalchemy_statements([
        insert(note).values(id=1, text="B retired"),
        delete(price).where(price.c.symbol == "B"),
    ], operation="delete"))
    assert result["index_statistics"] == {uid: "rebuilt"}
    assert stored() == {"_GLOBAL_": {"min": DAY[0], "max": DAY[2]},
                        "index_progress": {"A": DAY[2]}, "index_min": {"A": DAY[0]}}

    # An insert moves progress forward and an update moves it to the row's new time.
    assert write(insert(price).values(time_index=DAY[4], symbol="A", value=2.0))["index_statistics"] \
        == {uid: "rebuilt"}
    assert stored()["index_progress"] == {"A": DAY[4]}
    result = write(update(price).where(price.c.time_index == DAY[4]).values(time_index=DAY[5]),
                   operation="update")
    assert result["index_statistics"] == {uid: "rebuilt"}
    assert stored()["index_progress"] == {"A": DAY[5]}

    # Writes elsewhere, and reads, rebuild nothing.
    assert write(insert(note).values(id=2, text="unrelated"))["index_statistics"] == {}
    assert "index_statistics" not in write(select(price.c.symbol), operation="select")

    # Above the coordinate limit the write stands and the statistics stay as they were.
    with monkeypatch.context() as limit:
        limit.setattr(postgresql_time_index_stats, "MAX_INDEX_COORDINATES", 1)
        result = write(insert(price).values(time_index=DAY[6], symbol="C", value=3.0))
    assert result["index_statistics"] == {uid: "too_many_index_coordinates"}
    assert result["row_count"] == 1
    assert stored()["index_progress"] == {"A": DAY[5]}

    # Emptying the table leaves no statistics, as delete-after-date does.
    assert write(delete(price), operation="delete")["index_statistics"] == {uid: "rebuilt"}
    assert stored() is None


def test_after_a_committed_write_each_table_is_rebuilt_and_stored_on_its_own(tmp_path, monkeypatch):
    """The path of engines whose tables commit apart from the catalog, such as PostgreSQL.

    The physical write has committed: a table whose statistics cannot be rebuilt or
    stored keeps them and reports why, and never fails the write or the other tables.
    """
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from metatables.api.app.routes import table_sql
    from metatables.api.backend.backends.access import DatabaseAccess, ExecutionIdentity
    from metatables.api.backend.backends.catalog import PostgreSQLCatalog
    from metatables.api.backend.backends.contracts import PhysicalIndexStatisticsError
    from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        RuntimeDataSource,
    )
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.models import Base, SQLTablePolicy, TimeIndexTable

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    source = RuntimeDataSource(
        uid=uuid4(), class_type="postgresql", status="AVAILABLE", storage_access_mode="read_write",
        connection=ConnectionSettings("127.0.0.1", 5432, "physical", "owner", None, "disable", "public",
                                      None, None, None, None, None),
    )
    old = {"_GLOBAL_": {"min": None, "max": "2026-01-03T00:00:00+00:00"},
           "index_progress": {"A": "2026-01-02T00:00:00+00:00", "B": "2026-01-03T00:00:00+00:00"},
           "index_min": {}}
    new = {"_GLOBAL_": {"min": "2026-01-01T00:00:00+00:00", "max": "2026-01-02T00:00:00+00:00"},
           "index_progress": {"A": "2026-01-02T00:00:00+00:00"},
           "index_min": {"A": "2026-01-01T00:00:00+00:00"}}
    names = ("kept", "emptied", "wide", "failing", "crashing", "hidden", "unstated", "unwritten")
    uids = {}
    with Session(engine) as session:
        for name in names:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source.uid, physical_table_name=name,
                management_mode="external_registered", schema_management_mode="external_registered",
                provisioning_status="active",
                time_index=TimeIndexSpec(
                    time_index_name="time_index", index_names=("time_index", "symbol"),
                    columns_by_name={"time_index": "timestamptz", "symbol": "text"},
                ),
            ))
            uids[name] = str(table.uid)
            session.get(TimeIndexTable, table.uid).index_stats = {} if name == "unstated" else old
            session.add(SQLTablePolicy(table_uid=table.uid, schema_name="public", table_name=name,
                                       writable=True))
        session.commit()
    readable = frozenset(("public", name) for name in names if name != "hidden")
    identity = ExecutionIdentity(uuid4(), "caller_role", "secret", readable, readable)
    calls = []

    def rebuild(*, source, physical_table_name, **_):
        assert source.execution_identity is identity  # Read as the caller, never as the API.
        calls.append(physical_table_name)
        if physical_table_name == "wide":
            raise PhysicalIndexStatisticsError("too_many_index_coordinates")
        if physical_table_name == "failing":
            raise PhysicalIndexStatisticsError("time_index_statistics_failed")
        if physical_table_name == "crashing":
            raise RuntimeError("the catalog or the physical read broke")
        if physical_table_name == "emptied":
            return {"_GLOBAL_": {"min": None, "max": None}, "index_progress": {}, "index_min": {}}
        return new

    monkeypatch.setattr(table_sql, "rebuild_index_statistics", rebuild)
    may_read = DatabaseAccess(SimpleNamespace(source=source)).may_read
    backend = SimpleNamespace(source=source, catalog=PostgreSQLCatalog(), access=SimpleNamespace(may_read=may_read))
    written = frozenset(("public", name) for name in names if name != "unwritten") | {("public", "other")}
    with Session(engine) as session:
        tables = table_sql._written_time_index_tables(session, backend, written)
        assert sorted(map(str, tables)) == sorted(uid for name, uid in uids.items() if name != "unwritten")
        session.commit()  # The write's own catalog transaction ends before the rebuilds.
        outcomes = table_sql._refresh_index_statistics(
            session, backend, identity, written, tables, shared=False
        )
    assert outcomes == {
        uids["kept"]: "rebuilt", uids["emptied"]: "rebuilt",
        uids["wide"]: "too_many_index_coordinates", uids["failing"]: "reconciliation_required",
        uids["crashing"]: "reconciliation_required", uids["hidden"]: "not_readable",
    }
    assert sorted(calls) == ["crashing", "emptied", "failing", "kept", "wide"]
    with Session(engine) as session:
        stored = {name: session.get(TimeIndexTable, UUID(uid)).index_stats for name, uid in uids.items()}
    assert stored == {"kept": new, "emptied": {}, "wide": old, "failing": old, "crashing": old,
                      "hidden": old, "unstated": {}, "unwritten": old}


def test_an_engine_that_cannot_tell_what_a_write_changed_rebuilds_what_its_caller_may_write(
    tmp_path, monkeypatch
):
    """MySQL and SQL Server report no written relations (MetaTables #141).

    After a compiled write there, the API rebuilds each time-index table of the
    DataSource that the caller may write and that keeps statistics; a read rebuilds none.
    """
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from metatables.api.app.routes import table_sql
    from metatables.api.backend.backends.access import DatabaseAccess, ExecutionIdentity
    from metatables.api.backend.backends.hosted import MySQLCatalog
    from metatables.api.backend.backends.restricted_sql import WRITTEN_RELATIONS
    from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
    from metatables.api.backend.integrations.runtime_data_sources import (
        ConnectionSettings,
        RuntimeDataSource,
    )
    from metatables.api.backend.persistence.catalog import CatalogRepository
    from metatables.api.backend.persistence.models import (
        Base,
        MetaTableColumn,
        SQLTablePolicy,
        TimeIndexTable,
    )

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    source = RuntimeDataSource(
        uid=uuid4(), class_type="mysql", status="AVAILABLE", storage_access_mode="read_write",
        connection=ConnectionSettings("127.0.0.1", 3306, "physical", "owner", None, "disable", "physical",
                                      None, None, None, None, None),
    )
    old = {"_GLOBAL_": {"min": None, "max": "2026-01-03T00:00:00+00:00"},
           "index_progress": {"A": "2026-01-03T00:00:00+00:00"}, "index_min": {}}
    new = {"_GLOBAL_": {"min": "2026-01-01T00:00:00+00:00", "max": "2026-01-02T00:00:00+00:00"},
           "index_progress": {"A": "2026-01-02T00:00:00+00:00"},
           "index_min": {"A": "2026-01-01T00:00:00+00:00"}}
    names = ("mine", "theirs", "unstated")
    uids = {}
    with Session(engine) as session:
        for name in names:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source.uid, physical_table_name=name,
                management_mode="external_registered", schema_management_mode="external_registered",
                provisioning_status="active",
                time_index=TimeIndexSpec(
                    time_index_name="time_index", index_names=("time_index", "symbol"),
                    columns_by_name={"time_index": "timestamptz", "symbol": "text"},
                ),
            ))
            uids[name] = str(table.uid)
            session.get(TimeIndexTable, table.uid).index_stats = {} if name == "unstated" else old
            # A MySQL table's policy holds its database as the schema.
            session.add(SQLTablePolicy(table_uid=table.uid, schema_name="physical", table_name=name,
                                       writable=True))
            session.add_all([MetaTableColumn(meta_table_uid=table.uid, name=column, data_type=kind)
                             for column, kind in (("time_index", "timestamptz"), ("symbol", "text"),
                                                  ("price", "float"))])
        session.commit()
    readable = frozenset(("physical", name) for name in names)
    identity = ExecutionIdentity(uuid4(), "caller_role", "secret", readable,
                                 readable - {("physical", "theirs")})
    rebuilt = []

    def rebuild(*, source, physical_table_name, column_types, **_):
        assert source.execution_identity is identity  # Read as the caller, never as the API.
        assert column_types == {"time_index": "timestamptz", "symbol": "text"}
        rebuilt.append(physical_table_name)
        return new

    def executor(*, source, identity, operation, **_):
        # As MySQL's and SQL Server's executors do: a write cannot say what it changed.
        return {"ok": True, **({WRITTEN_RELATIONS: None} if operation != "select" else {})}

    monkeypatch.setattr(table_sql, "rebuild_index_statistics", rebuild)
    backend = SimpleNamespace(source=source, catalog=MySQLCatalog(), access=SimpleNamespace(
        admit_committed=lambda session, actor, *, write: identity,
        may_read=DatabaseAccess(SimpleNamespace(source=source)).may_read))
    with Session(engine) as session:
        result = table_sql._execute(executor, backend, session, None, operation="delete")
    assert result == {"ok": True, "index_statistics": {uids["mine"]: "rebuilt"}}
    assert rebuilt == ["mine"]
    with Session(engine) as session:
        stored = {name: session.get(TimeIndexTable, UUID(uid)).index_stats for name, uid in uids.items()}
        assert table_sql._execute(executor, backend, session, None, operation="select") == {"ok": True}
    assert stored == {"mine": new, "theirs": old, "unstated": {}}
    assert rebuilt == ["mine"]
