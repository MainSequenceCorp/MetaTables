"""Real SQLite transaction and communication behavior beneath shared operations."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from alembic import command
from mainsequence.code_repository_context import GitCodeRepositorySourceContext
from sqlalchemy import create_engine, inspect

from metatables.api.backend.backends.contracts import SQLExecutionError, TimeIndexConstraintError


def execute_fixture_sql(*, source, sql_text, operation="select", **kwargs):
    # This integration fixture owns its application schema explicitly. Exercise
    # the real SQLite authorizer without introducing a privileged SQL executor.
    import sqlite3

    from metatables.api.backend.backends.access import ExecutionIdentity
    from metatables.api.backend.backends.registry import backend_for
    with sqlite3.connect(source.connection.path.as_uri() + "?mode=rw", uri=True) as raw:
        tables = frozenset(("main", row[0]) for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    identity = ExecutionIdentity(uuid4(), "fixture", None, tables, tables)
    return backend_for(source).sql.execute(identity=identity, sql_text=sql_text, operation=operation, **kwargs)

from metatables.api.backend.backends.adapters.postgresql_time_index_write import (
    TimeIndexWriteError,
    write_postgresql_time_index_chunk,
)
from metatables.api.backend.backends.adapters.sqlite_introspection import validate_sqlite_contract
from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.examples.tutorial.migrations import migration
from metatables.examples.tutorial.operations import INSTRUMENTS
from metatables.examples.tutorial.tables import Asset, DailyClose
from metatables.migrations import alembic_config_for_provider


@pytest.fixture
def sqlite_source(tmp_path):
    source = GitCodeRepositorySourceContext(
        tmp_path, "https://example.test/repo", "test", "refs/heads/test", "a" * 40
    )
    workspace = select_local_workspace(
        source=source,
        values={"METATABLES_LOCAL_STORAGE_DIR": str(tmp_path)},
    )
    workspace.tables_path.parent.mkdir(parents=True, exist_ok=True)
    uri = "sqlite:///" + str(workspace.tables_path)
    config = alembic_config_for_provider(migration, sqlalchemy_url=uri)
    config.set_main_option("sqlalchemy.echo", "false")
    command.upgrade(config, "head")
    engine = create_engine(uri)
    with engine.begin() as connection:
        connection.execute(Asset.__table__.insert(), list(INSTRUMENTS))
    yield workspace.data_source, engine
    engine.dispose()


def test_serialized_writers_and_failed_replacement_preserve_existing_rows(sqlite_source):
    source, engine = sqlite_source
    moment = datetime(2026, 1, 1, 0, 0, 0, 123456, tzinfo=timezone.utc)

    def write(value, symbol="SPY"):
        return write_postgresql_time_index_chunk(
            source=source,
            physical_schema="public",
            physical_table_name=DailyClose.__tablename__,
            time_index_name="time_index",
            identity_dimensions=["symbol"],
            allowed_columns=["time_index", "symbol", "adjusted_close"],
            records=[{"time_index": moment, "symbol": symbol, "adjusted_close": value}],
            overwrite=True,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(write, range(20)))
    assert all(result.inserted_count == 1 for result in results)
    query = f'SELECT * FROM "{DailyClose.__tablename__}"'
    before = execute_fixture_sql(source=source, sql_text=query)["rows"]
    assert len(before) == 1 and before[0]["time_index"].endswith("123456+00:00")
    # NOT NULL fails after overlap deletion; the physical transaction restores it.
    with pytest.raises(TimeIndexConstraintError) as refused:
        write(None)
    assert (refused.value.kind, refused.value.columns) == ("not_null", ("adjusted_close",))
    assert execute_fixture_sql(source=source, sql_text=query)["rows"] == before
    # SQLite names no foreign key or value; the write finds both (#157).
    (key,) = inspect(engine).get_foreign_keys(DailyClose.__tablename__)
    with pytest.raises(TimeIndexConstraintError) as refused:
        write(10, "UNKNOWN")
    assert refused.value.detail() == {
        "code": "time_index_constraint_violation",
        "kind": "foreign_key",
        "constraint": key["name"],
        "columns": ["symbol"],
        "value": "UNKNOWN",
        "message": (
            "symbol = 'UNKNOWN' has no row in the table that foreign key "
            f"{key['name']} references."
        ),
    }
    assert execute_fixture_sql(source=source, sql_text=query)["rows"] == before
    with pytest.raises(TimeIndexWriteError):
        write_postgresql_time_index_chunk(
            source=source,
            physical_schema="public",
            physical_table_name="not_migrated",
            time_index_name="time_index",
            identity_dimensions=[],
            allowed_columns=["time_index"],
            records=[{"time_index": moment}],
            overwrite=False,
        )
    assert "not_migrated" not in inspect(engine).get_table_names()


def test_sqlite_rejects_unrepresentable_contracts_before_effects():
    for contract in (
        {"physical": {"schema": "analytics"}},
        {"columns": [{"name": "unsigned", "data_type": "uint64"}]},
        {"columns": [{"name": "array", "backend_type": "INTEGER[]"}]},
        {"indexes": [{"name": "special", "method": "gin"}]},
    ):
        with pytest.raises(DataSourceAdmissionError):
            validate_sqlite_contract(contract)
    with pytest.raises(DataSourceAdmissionError) as rejected:
        validate_sqlite_contract({"physical": {"table_name": "positions"},
                                  "columns": [{"name": "lots", "backend_type": "INTEGER[]"}]})
    assert rejected.value.field == "table_contract.columns.lots"
    assert "'lots'" in str(rejected.value) and "positions" in str(rejected.value)


def test_sqlite_runs_postgresql_jsonb_as_json_and_numeric_as_numbers(sqlite_source):
    source, engine = sqlite_source
    from decimal import Decimal

    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import Column, Integer, MetaData, Numeric, Table
    from sqlalchemy.dialects.postgresql import JSONB

    import metatables.migrations.sqlite  # noqa: F401  Registers the SQLite JSONB rule.
    from metatables.api.backend.backends.adapters.sqlite_introspection import (
        introspect_sqlite_table,
    )

    columns = [{"name": "payload", "data_type": "jsonb", "backend_type": "JSONB"},
               {"name": "amount", "data_type": "numeric", "backend_type": "NUMERIC(38, 18)"}]
    validate_sqlite_contract({"columns": columns})
    metadata = MetaData()
    Table("typed_numbers", metadata, Column("id", Integer, primary_key=True),
          Column("payload", JSONB()), Column("amount", Numeric(38, 18)))
    with engine.begin() as connection:
        metadata.create_all(connection)
        context = MigrationContext.configure(connection, opts={
            "compare_type": True,
            "include_name": lambda name, kind, _parents: kind != "table" or name == "typed_numbers",
        })
        assert compare_metadata(context, metadata) == []
    snapshot = introspect_sqlite_table(source=source, physical_schema="public",
                                       physical_table_name="typed_numbers")
    assert {c["name"]: (c["data_type"], c["backend_type"]) for c in snapshot["columns"]} == {
        "id": ("int64", "INTEGER"), "payload": ("json", "JSON"), "amount": ("numeric", "NUMERIC(38, 18)")}
    inserted = execute_fixture_sql(
        source=source,
        operation="insert",
        sql_text="INSERT INTO typed_numbers (id, payload, amount) VALUES (1, :payload, :amount), (2, NULL, :whole) RETURNING *",
        parameters={"payload": {"nodes": [0.5, 1]}, "amount": Decimal("1234.000125"), "whole": Decimal("100")},
    )["rows"]
    assert inserted[0]["payload"] == {"nodes": [0.5, 1]}
    assert Decimal(str(inserted[0]["amount"])) == Decimal("1234.000125")
    selected = execute_fixture_sql(source=source, sql_text="SELECT id FROM typed_numbers WHERE amount > :limit ORDER BY amount",
                                   parameters={"limit": Decimal("99.5")})["rows"]
    assert [row["id"] for row in selected] == [2, 1]


def test_postgresql_style_alter_revisions_run_through_sqlite_batch_mode(tmp_path):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import Column, Integer, String, event, text

    from metatables.migrations.sqlite import AUTO_BATCH_OPTION, check_foreign_keys

    engine = create_engine(f"sqlite:///{tmp_path / 'batch.sqlite'}")
    event.listen(engine, "connect", lambda raw, _record: raw.execute("PRAGMA foreign_keys = OFF"))
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY, code TEXT)")
        connection.exec_driver_sql("CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER, "
                                   "CONSTRAINT fk_child_parent FOREIGN KEY (parent_id) REFERENCES parent (id) ON DELETE CASCADE)")
        connection.exec_driver_sql("INSERT INTO parent VALUES (1, 'a'), (2, 'b')")
        connection.exec_driver_sql("INSERT INTO child VALUES (10, 1), (11, 2)")
        op = Operations(MigrationContext.configure(connection, opts={AUTO_BATCH_OPTION: True}))
        # The same calls a PostgreSQL revision makes; none of them is native SQLite DDL.
        op.add_column("parent", Column("status", String(), nullable=True))
        op.alter_column("parent", "code", existing_type=String(), nullable=False)
        op.create_unique_constraint("uq_parent_code", "parent", ["code"])
        op.drop_constraint("fk_child_parent", "child", type_="foreignkey")
        op.create_foreign_key("fk_child_parent_restrict", "child", "parent", ["parent_id"], ["id"])
        op.alter_column("child", "parent_id", existing_type=Integer(), nullable=False)
        op.create_index("ix_parent_active", "parent", ["status"], unique=True,
                        postgresql_where=text("status = 'active'"))
        check_foreign_keys(connection)
        inspector = inspect(connection)
        assert [fk["name"] for fk in inspector.get_foreign_keys("child")] == ["fk_child_parent_restrict"]
        assert [c["nullable"] for c in inspector.get_columns("child") if c["name"] == "parent_id"] == [False]
        assert [u["name"] for u in inspector.get_unique_constraints("parent")] == ["uq_parent_code"]
        index = next(i for i in inspector.get_indexes("parent") if i["name"] == "ix_parent_active")
        assert str(index["dialect_options"]["sqlite_where"]) == "status = 'active'"
        # Rebuilding the parent kept every child row instead of cascading.
        assert connection.exec_driver_sql("SELECT id, parent_id FROM child ORDER BY id").all() == [(10, 1), (11, 2)]
        connection.exec_driver_sql("INSERT INTO child VALUES (12, 99)")
        with pytest.raises(RuntimeError, match="child"):
            check_foreign_keys(connection)
        connection.exec_driver_sql("DELETE FROM child WHERE id = 12")
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        with pytest.raises(RuntimeError, match="foreign_keys=OFF"):
            Operations(MigrationContext.configure(connection, opts={AUTO_BATCH_OPTION: True})).add_column(
                "parent", Column("note", String()))
    engine.dispose()


def test_sub_microsecond_timestamps_fail_before_serialization():
    from metatables.api.backend.contracts.values import utc_timestamp
    from metatables.models.dtype_codec import TIMESTAMP_TZ, serialize_remote_value

    for validate in (lambda v: serialize_remote_value(v, TIMESTAMP_TZ), utc_timestamp):
        with pytest.raises(ValueError):
            validate("2026-01-01T00:00:00.123456789Z")


def test_sqlite_value_binding_preserves_uuid_boolean_null_json_and_signed_integer(sqlite_source):
    source, engine = sqlite_source
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import JSON, BigInteger, Boolean, Column, String, Uuid

    with engine.begin() as connection:
        Operations(MigrationContext.configure(connection)).create_table(
            "typed_values",
            Column("uid", Uuid(), primary_key=True),
            Column("enabled", Boolean(), nullable=False),
            Column("payload", JSON()),
            Column("large", BigInteger()),
            Column("optional", String()),
        )
    uid = uuid4()
    result = execute_fixture_sql(
        source=source,
        operation="insert",
        sql_text="INSERT INTO typed_values (uid, enabled, payload, large, optional) VALUES (:uid, :enabled, :payload, :large, :optional) RETURNING *",
        parameters={
            "uid": uid,
            "enabled": True,
            "payload": {"list": [1, None, False]},
            "large": 2**63 - 1,
            "optional": None,
        },
    )
    assert result["row_count"] == 1
    row = result["rows"][0]
    assert UUID(row["uid"]) == uid
    assert row["enabled"] is True and row["optional"] is None
    assert row["payload"] == {"list": [1, None, False]}
    assert row["large"] == 2**63 - 1
    selected = execute_fixture_sql(
        source=source,
        sql_text="SELECT * FROM typed_values WHERE uid = :uid",
        parameters={"uid": uid},
    )
    assert selected["rows"] == result["rows"]


@pytest.mark.parametrize("selection_kind", ["filter", "coordinate", "range", "flat_range"])
def test_uuid_coordinate_reads_and_deletes_match_migrated_storage(sqlite_source, selection_kind):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import Column, DateTime, Float, Uuid

    from metatables.api.backend.backends.adapters.postgresql_time_index_delete import (
        delete_postgresql_time_index_tail,
    )
    from metatables.api.backend.backends.adapters.postgresql_time_index_queries import (
        fetch_postgresql_time_index_query,
    )
    from metatables.api.backend.contracts.values import coerce_selection

    source, engine = sqlite_source
    with engine.begin() as connection:
        Operations(MigrationContext.configure(connection)).create_table(
            "uuid_prices",
            Column("time_index", DateTime(timezone=True), primary_key=True),
            Column("asset_uid", Uuid(), primary_key=True),
            Column("value", Float()),
        )
    first, second = uuid4(), uuid4()
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    common = dict(
        source=source,
        physical_schema="public",
        physical_table_name="uuid_prices",
        time_index_name="time_index",
        identity_dimensions=["asset_uid"],
    )
    write_postgresql_time_index_chunk(
        **common,
        allowed_columns=["time_index", "asset_uid", "value"],
        records=[{"time_index": moment, "asset_uid": uid, "value": 1.0} for uid in (first, second)],
        overwrite=False,
    )
    selections = {
        "filter": {"dimension_filters": {"asset_uid": [str(first)]}},
        "coordinate": {"index_coordinates": [{"asset_uid": str(first)}]},
        "range": {
            "dimension_range_map": [
                {"coordinate": {"asset_uid": str(first)}, "start_date": moment.isoformat()}
            ]
        },
        "flat_range": {
            "dimension_range_map": [{"asset_uid": str(first), "start_date": moment.isoformat()}]
        },
    }
    selected = coerce_selection(
        dict(dimension_filters=None, index_coordinates=None, dimension_range_map=None)
        | selections[selection_kind],
        {"asset_uid": "uuid"},
    )
    result = fetch_postgresql_time_index_query(
        **common, **selected, allowed_columns=["time_index", "asset_uid", "value"]
    )
    assert len(result["results"]) == 1 and UUID(result["results"][0]["asset_uid"]) == first
    deleted = delete_postgresql_time_index_tail(**common, **selected, after_date=None)
    assert deleted.deleted_count == 1 and not deleted.table_empty
    remaining = execute_fixture_sql(source=source, sql_text="SELECT asset_uid FROM uuid_prices")[
        "rows"
    ]
    assert len(remaining) == 1 and UUID(remaining[0]["asset_uid"]) == second


def test_compiled_temporal_parameters_reject_precision_loss(sqlite_source):
    from metatables.api.backend.backends.contracts import SQLExecutionError

    source, _ = sqlite_source
    with pytest.raises(ValueError):
        execute_fixture_sql(
            source=source,
            sql_text="SELECT :moment",
            parameters={"moment": "2026-01-01T00:00:00.123456789Z"},
            parameter_types={"moment": "timestamptz"},
        )


def test_missing_store_is_secret_safe_and_never_created(sqlite_source, tmp_path):
    from dataclasses import replace

    from metatables.api.backend.backends.adapters.postgresql_connection import (
        PhysicalConnectionUnavailable,
    )
    from metatables.api.backend.backends.adapters.postgresql_introspection import (
        PhysicalIntrospectionError,
        introspect_postgresql_table,
    )

    source, _ = sqlite_source
    missing = tmp_path / "missing-store.sqlite"
    source = replace(source, connection=replace(source.connection, path=missing))
    with pytest.raises(Exception) as connect_failure:
        execute_fixture_sql(source=source, sql_text="SELECT 1")
    assert str(missing) not in str(connect_failure.value)
    with pytest.raises(PhysicalIntrospectionError) as introspect_failure:
        introspect_postgresql_table(
            source=source, physical_schema="public", physical_table_name="orders"
        )
    assert str(missing) not in str(introspect_failure.value)
    assert not missing.exists()
