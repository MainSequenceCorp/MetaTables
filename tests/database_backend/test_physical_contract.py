from datetime import datetime, timezone

import pytest

from metatables.api.backend.backends.contracts import TimeIndexConstraintError, TimeIndexWriteError


def arguments(source, physical_table):
    return dict(
        physical_schema=source.connection.default_schema,
        physical_table_name=physical_table.name,
        time_index_name="at",
        identity_dimensions=["symbol"],
        allowed_columns=["at", "symbol", "value"],
    )


def test_chunk_replace_read_statistics_delete(backend, source, physical_table):
    command = arguments(source, physical_table)

    def record(day, value, symbol="A"):
        return dict(
            at=datetime(2026, 1, day, tzinfo=timezone.utc).isoformat(), symbol=symbol, value=value
        )

    first = backend.tables.write_chunk(
        **command,
        records=[record(1, 1), record(2, 2), record(3, 3), record(2, 9, "B")],
        overwrite=False,
    )
    assert first.inserted_count == 4
    backend.tables.write_chunk(**command, records=[record(1, 11), record(3, 33)], overwrite=True)
    page = backend.tables.query(**command, limit=2)
    assert page["returned_count"] == 2 and page["next_offset"] == 2
    all_rows = backend.tables.query(**command)["results"]
    assert len(all_rows) == 3
    assert {row["value"] for row in all_rows} == {11, 33, 9}
    latest = backend.tables.query(**command, latest=True)
    assert len(latest) == 2 and {row["value"] for row in latest} == {33, 9}
    tail = backend.tables.tail(**command, dimension_filters=None, columns=None, limit=1, offset=0)
    assert tail.rows[0]["value"] == 33 and tail.has_more
    stats_command = {k: v for k, v in command.items() if k != "allowed_columns"}
    stats = backend.tables.statistics(**stats_command)
    assert set(stats.coordinate_max) == {"A", "B"}
    deleted = backend.tables.delete_tail(
        **stats_command,
        after_date=record(3, 0)["at"],
        dimension_filters=None,
        index_coordinates=None,
        dimension_range_map=None,
    )
    assert deleted.deleted_count == 1 and not deleted.table_empty
    before = backend.tables.query(**command)["results"]
    with pytest.raises(TimeIndexConstraintError) as refused:
        backend.tables.write_chunk(**command, records=[record(4, 1), record(4, 2)], overwrite=False)
    assert refused.value.kind == "unique"  # Every engine names a refused row (#157).
    assert backend.tables.query(**command)["results"] == before


def test_write_admission_and_scope_fail_closed(backend, source, physical_table):
    from dataclasses import replace

    from metatables.api.backend.backends.contracts import SQLExecutionError
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError

    readonly = replace(
        source, storage_access_mode='read_only'
    )
    with pytest.raises(DataSourceAdmissionError):
        backend_for(readonly).tables.write_chunk(
            **arguments(source, physical_table),
            records=[dict(at="2026-01-01T00:00:00+00:00", symbol="A", value=1)],
            overwrite=False,
        )
    # SQL authorization is verified by real restricted sessions in test_sql_security.
    assert not hasattr(backend.sql, "authorize")


def test_backend_contract_and_unknown_engine(source, backend):
    from metatables.api.backend.backends.contracts import (
        CatalogBackend,
        DatabaseBackend,
        SQLBackend,
        TableBackend,
    )
    from metatables.api.backend.backends.registry import engine_descriptor
    from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

    assert isinstance(backend, DatabaseBackend)
    assert isinstance(backend.tables, TableBackend)
    assert isinstance(backend.sql, SQLBackend)
    assert isinstance(backend.catalog, CatalogBackend)
    with pytest.raises(DataSourceIntegrationError):
        engine_descriptor("unsupported")


def test_declared_uuid_json_boolean_and_timestamp_round_trip(engine, source, backend):
    from uuid import uuid4

    import sqlalchemy as sa

    from metatables.api.backend.persistence.database import catalog_migration_connection

    schema = backend.catalog.schema(source.connection.default_schema)
    table = sa.Table(
        "typed_values",
        sa.MetaData(),
        sa.Column("at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("symbol", sa.String(32), primary_key=True),
        sa.Column("uid", sa.Uuid),
        sa.Column("payload", sa.JSON),
        sa.Column("enabled", sa.Boolean),
        schema=schema,
    )
    # The schema is supplied by an approved provider; the stored catalog keeps
    # its logical declarations even where the physical types lose that meaning.
    with catalog_migration_connection(engine) as connection:
        table.create(connection)
    types = dict(at="datetime", symbol="string", uid="uuid", payload="json", enabled="bool")
    uid = uuid4()
    command = dict(
        physical_schema=source.connection.default_schema,
        physical_table_name=table.name,
        time_index_name="at",
        identity_dimensions=["symbol"],
        allowed_columns=list(types),
        column_types=types,
    )
    backend.tables.write_chunk(
        **command,
        records=[
            dict(
                at="2026-01-01T12:34:56+00:00",
                symbol="A",
                uid=uid,
                payload={"items": [1, "two"]},
                enabled=True,
            )
        ],
        overwrite=False,
    )
    rows = backend.tables.query(**command)["results"]
    assert len(rows) == 1 and str(rows[0]["uid"]).replace("-", "") == uid.hex
    assert rows[0]["payload"] == {"items": [1, "two"]} and rows[0]["enabled"] is True
    instant = rows[0]["at"]
    if isinstance(instant, str):
        instant = datetime.fromisoformat(instant)
    assert instant == datetime(2026, 1, 1, 12, 34, 56, tzinfo=timezone.utc)
    # Every engine rebuilds statistics (MetaTables #141) and keys them as the client
    # spells the values, whatever it stores: a UUID dashed, a boolean `true` (#140).
    rebuilt = backend.tables.rebuild_statistics(
        physical_schema=source.connection.default_schema, physical_table_name=table.name,
        time_index_name="at", identity_dimensions=["uid", "enabled"], column_types=types,
    )
    assert {key: list(value) for key, value in rebuilt["index_progress"].items()} == {
        str(uid): ["true"]
    }


def test_disabled_source_cannot_read_or_write(source, physical_table):
    from dataclasses import replace

    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError

    disabled = replace(
        source, storage_access_mode='disabled'
    )
    target = backend_for(disabled)
    with pytest.raises(DataSourceAdmissionError):
        target.tables.query(**arguments(source, physical_table))
    with pytest.raises(DataSourceAdmissionError):
        target.tables.write_chunk(
            **arguments(source, physical_table),
            records=[dict(at="2026-01-01T00:00:00Z", symbol="A", value=1)],
            overwrite=False,
        )


def test_lost_commit_acknowledgement_reports_unknown_without_replay(
    engine, backend, source, physical_table, monkeypatch
):
    from contextlib import contextmanager

    from metatables.api.backend.backends.contracts import TimeIndexWriteOutcomeUnknown

    if source.class_type in {"sqlite", "postgresql", "timescale_db"}:
        # Inject only the driver acknowledgement failure; physical work is real.
        import metatables.api.backend.backends.adapters.postgresql_time_index_write as adapter

        original = adapter.open_postgresql_connection

        class LostAcknowledgement:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def commit(self):
                self.connection.commit()
                raise adapter.DATABASE_ERRORS[0]("lost commit acknowledgement")

        @contextmanager
        def connect(*args, **kwargs):
            with original(*args, **kwargs) as connection:
                yield LostAcknowledgement(connection)

        monkeypatch.setattr(adapter, "open_postgresql_connection", connect)
    else:
        import sqlalchemy as sa

        def lose_acknowledgement(connection):
            connection.connection.driver_connection.commit()
            raise sa.exc.OperationalError(None, None, RuntimeError("lost commit acknowledgement"))

        sa.event.listen(engine, "commit", lose_acknowledgement)
        monkeypatch.setattr(backend.catalog, "open_engine", lambda *args, **kwargs: engine)
    try:
        with pytest.raises(TimeIndexWriteOutcomeUnknown):
            backend.tables.write_chunk(
                **arguments(source, physical_table),
                records=[dict(at="2026-01-01T00:00:00Z", symbol="A", value=1)],
                overwrite=False,
            )
    finally:
        if source.class_type in {"mysql", "mssql"}:
            sa.event.remove(engine, "commit", lose_acknowledgement)
    assert len(backend.tables.query(**arguments(source, physical_table))["results"]) == 1


def test_failed_physical_write_preserves_catalog_transaction(
    engine, source, physical_table, backend
):
    from dataclasses import replace
    from uuid import uuid4

    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from metatables.api.backend.backends.contracts import OperationContext
    from metatables.api.backend.backends.registry import backend_for
    from metatables.api.backend.persistence.database import upgrade_catalog
    from metatables.api.backend.persistence.models import Label

    upgrade_catalog(engine)
    uid = uuid4()
    with Session(engine) as session:
        session.add(Label(uid=uid, name="pending_outer_change", slug="pending-outer-change"))
        session.flush()
        borrow = backend.descriptor.borrow_request_transaction
        target = backend_for(
            replace(
                source,
                operation_context=OperationContext(
                    source.uid,
                    owner="request" if borrow else "adapter",
                    session=session if borrow else None,
                ),
            )
        )
        record = dict(at="2026-01-01T00:00:00Z", symbol="A", value=1)
        with pytest.raises(TimeIndexWriteError):
            target.tables.write_chunk(
                **arguments(source, physical_table), records=[record, record], overwrite=False
            )
        assert session.in_transaction()
        assert session.get(Label, uid).name == "pending_outer_change"
        session.commit()
    with engine.connect() as connection:
        assert (
            connection.scalar(sa.select(Label.name).where(Label.uid == uid))
            == "pending_outer_change"
        )
    assert backend.tables.query(**arguments(source, physical_table))["results"] == []
