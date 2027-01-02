"""An upload the database fails says where and why, and writes nothing (MetaTables #201)."""

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pandas as pd
import pytest
import sqlalchemy as sa

from metatables import TimeIndexTableUpdate, TransferConstraintError, TransferWriteError
from metatables.api.app.auth.boundary import trusted_actor_facts
from metatables.api.app.routes import update_chunk_insert
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.domain.permission_rules import TrustedActorFacts
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.database import catalog_migration_connection
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import TimeIndexTable
from metatables.api.backend.persistence.updates import UpdateRepository
from metatables.models import base

INDEX = ("time_index", "entity_id", "event_id", "revision")
COLUMNS = {
    "time_index": "datetime", "entity_id": "string", "event_id": "string", "revision": "string",
    "observed_at": "datetime", "measure_a": "float64", "measure_b": "float64", "kind": "string",
    "batch_uid": "uuid",
}
OPTIONAL = {"batch_uid"}
NATIVE = {"sqlite", "postgresql", "timescale_db"}  # Written through the database's own driver.


def eight_rows():
    """The issue's shape: two entities, four timestamps each, eight hours apart."""
    times = pd.date_range("2026-01-01", periods=4, freq="8h", tz="UTC")
    return pd.DataFrame([
        {"time_index": at, "entity_id": entity, "event_id": f"{entity}-{number}",
         "revision": f"{entity}-{number}".ljust(64, "0"), "observed_at": at,
         "measure_a": number + 0.5, "measure_b": -float(number), "kind": "regular"}
        for entity in ("entity-a", "entity-b") for number, at in enumerate(times)
    ])


@pytest.fixture
def events(api_client, engine, source, monkeypatch):
    """A new table of the issue's shape, and the installed client uploading to it."""
    from metatables.client import transport, upload
    from metatables.client.transfer import DEFAULT_LIMITS

    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    metadata = sa.MetaData()
    parent = sa.Table("entities", metadata, sa.Column("identifier", sa.String(255), primary_key=True),
                      schema=schema)
    batches = sa.Table("batches", metadata, sa.Column("uid", sa.Uuid, primary_key=True), schema=schema)

    def required(name, kind, *arguments):
        return sa.Column(name, kind, *arguments, nullable=False)

    table = sa.Table(
        "events", metadata,
        required("time_index", sa.DateTime(timezone=True)),
        required("entity_id", sa.String(255), sa.ForeignKey(parent.c.identifier, name="events_entity_fkey")),
        required("event_id", sa.String(255)), required("revision", sa.String(64)),
        required("observed_at", sa.DateTime(timezone=True)),
        required("measure_a", sa.Float), required("measure_b", sa.Float), required("kind", sa.String(32)),
        sa.Column("batch_uid", sa.Uuid, sa.ForeignKey(batches.c.uid, name="events_batch_fkey")),
        sa.Index("events_index", *INDEX, unique=True), schema=schema,
    )
    with catalog_migration_connection(engine) as connection:
        metadata.create_all(connection)
        connection.execute(sa.insert(parent), [{"identifier": name} for name in ("entity-a", "entity-b")])

    def register(session, name, columns, keys, **options):
        return CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=source.uid, physical_schema=source.connection.default_schema,
            physical_table_name=name, management_mode="external_registered",
            schema_management_mode="external_registered", provisioning_status="active",
            table_contract={
                "physical": {"schema": source.connection.default_schema, "table_name": name},
                "columns": [dict(name=column, data_type=kind, nullable=column in OPTIONAL, primary_key=column in keys)
                            for column, kind in columns.items()],
            }, **options))

    with api_client.factory() as session:
        parent_uid = register(session, "entities", {"identifier": "string"}, ("identifier",)).uid
        registered = register(session, "events", COLUMNS, INDEX, time_index=TimeIndexSpec(
            time_index_name=INDEX[0], index_names=INDEX, columns_by_name=COLUMNS))
        update = UpdateRepository(session).register_update(
            output_table_uid=registered.uid, update_hash="events_v1", build_configuration={})
        table_uid, update_uid = registered.uid, update.uid
        GrantRepository(session).set_table_grant(
            table_uid=table_uid, principal_kind="user", principal_uid=api_client.user, role="owner")
        session.commit()
    api_client.app.dependency_overrides[trusted_actor_facts] = lambda: TrustedActorFacts(
        api_client.user, True, frozenset(), False)

    def request(*, r_type, url, payload=None, **kwargs):
        return api_client.http.request(r_type, urlsplit(url).path, json=(payload or {}).get("json"),
                                       params=(payload or {}).get("params"))

    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
    monkeypatch.setattr(upload, "effective_transfer_limits", lambda resource: DEFAULT_LIMITS)
    for module, name in ((base, "make_request"), (base, "data_request"), (transport, "data_request"),
                         (upload, "data_request")):
        monkeypatch.setattr(module, name, request)

    def send(frame, **options):
        return TimeIndexTableUpdate.post_data_frame_in_chunks(
            frame, chunk_size=10_000, table_update=SimpleNamespace(uid=str(update_uid)),
            index_names=list(INDEX), time_index_name=INDEX[0], **options)

    def rows():
        with engine.connect() as connection:
            return connection.scalar(sa.select(sa.func.count()).select_from(table))

    def progress():
        with api_client.factory() as session:
            return (session.get(TimeIndexTable, table_uid).index_stats or {}).get("index_progress") or {}

    def receipt(key):
        return api_client.http.get(f"/time-index-table-updates/{update_uid}/upload-receipts/{key}/").json()

    def let_read_parent():
        with api_client.factory() as session:
            GrantRepository(session).set_table_grant(
                table_uid=parent_uid, principal_kind="user", principal_uid=api_client.user, role="data_viewer")
            session.commit()

    return SimpleNamespace(
        send=send, rows=rows, progress=progress, receipt=receipt, let_read_parent=let_read_parent,
        table=table)


@pytest.mark.parametrize("reads_parent", [True, False])
def test_eight_rows_under_a_composite_index_persist_with_their_progress(events, reads_parent):
    # A write's foreign keys belong to the written table: looking up the referenced row
    # needs no grant on its table (ADR 0007).
    if reads_parent:
        events.let_read_parent()
    frame = eight_rows()
    events.send(frame)
    assert events.rows() == 8
    progress = events.progress()
    for row in frame.itertuples():
        recorded = progress[row.entity_id][row.event_id][row.revision]
        assert pd.Timestamp(recorded) == row.time_index


def fail_step(monkeypatch, source, table, step):
    """Make the database itself refuse a statement of one step, after the rows went in.

    MySQL and SQL Server are asked for a column the written table does not have. For a table
    that does not exist, MySQL answers a login without access to it "denied" (#213).
    """
    if source.class_type in NATIVE:
        import metatables.api.backend.backends.adapters.postgresql_time_index_write as adapter

        name = {"insert": "insert_rows", "statistics": "rebuild_index_statistics"}[step]
        original = getattr(adapter, name)

        def broken(cursor, *arguments, **options):
            original(cursor, *arguments, **options)
            cursor.execute("SELECT private_column FROM missing_relation")

        monkeypatch.setattr(adapter, name, broken)
    elif step == "statistics":
        from metatables.api.backend.backends.relational import RelationalTables

        monkeypatch.setattr(RelationalTables, "extrema", lambda self, connection, *arguments, **options:
                            connection.execute(sa.select(sa.column("private_column")).select_from(table)))
    else:
        from metatables.api.backend.backends import relational

        original = sa.insert
        monkeypatch.setattr(relational.sa, "insert", lambda written: original(
            sa.table(written.name, *map(sa.column, (*written.c.keys(), "private_column")), schema=written.schema)
        ).values(private_column=sa.literal_column("1")))


@pytest.mark.parametrize("step", ["insert", "statistics"])
def test_a_failed_step_is_named_and_leaves_no_rows_and_no_progress(events, source, monkeypatch, step):
    logged, trace_id = {}, uuid4().hex
    monkeypatch.setattr(update_chunk_insert, "log_fields", lambda scope: logged)
    monkeypatch.setattr(update_chunk_insert, "current_trace_id", lambda: trace_id)
    with monkeypatch.context() as broken:
        fail_step(broken, source, events.table, step)
        with pytest.raises(TransferWriteError) as failed:
            events.send(eight_rows())
    error = failed.value
    # SQLite has one code for every SQL error; the others say what the statement names is missing.
    cause, transient = ("unknown", None) if source.class_type == "sqlite" else ("schema_mismatch", False)
    assert (error.step, error.cause, error.transient, error.trace_id) == (step, cause, transient, trace_id)
    assert error.database_code
    assert logged == {"write_failed_step": step, "write_failed_cause": cause,
                      "write_failed_database_code": error.database_code}
    for private in ("missing_relation", "private_column", "events", "SELECT"):
        assert private not in str(error)
    assert events.rows() == 0 and events.progress() == {}
    receipt = events.receipt(error.chunk_key)
    assert (receipt["status"], receipt["retry_allowed"]) == ("failed", True)
    # Whether the chunk may be sent again is the receipt's word, whatever the cause was.
    events.send(eight_rows(), operation_id=error.operation_id, retry_failed=True)
    assert events.rows() == 8 and set(events.progress()) == {"entity-a", "entity-b"}


def test_a_refused_row_keeps_its_structured_answer(events):
    frame = eight_rows()
    frame.loc[7, "entity_id"] = "unregistered"
    with pytest.raises(TransferConstraintError) as refused:
        events.send(frame)
    assert (refused.value.kind, refused.value.columns, refused.value.value) == (
        "foreign_key", ("entity_id",), "unregistered")
    assert events.rows() == 0 and events.progress() == {}


def test_a_refused_uuid_is_named_like_any_other_value(events):
    frame, missing = eight_rows(), str(uuid4())
    frame["batch_uid"] = None
    frame.loc[7, "batch_uid"] = missing
    with pytest.raises(TransferConstraintError) as refused:
        events.send(frame)
    assert (refused.value.kind, refused.value.constraint, refused.value.columns, refused.value.value) == (
        "foreign_key", "events_batch_fkey", ("batch_uid",), missing)
    assert events.rows() == 0 and events.progress() == {}


def test_a_lock_another_transaction_holds_is_reported_as_passing(events, engine, source):
    if source.class_type not in {"postgresql", "timescale_db"}:
        return  # The others lock the database or wait 30 seconds; their lock step is tested without a server.
    with engine.connect() as other, other.begin():
        other.exec_driver_sql("LOCK TABLE public.events IN ROW EXCLUSIVE MODE")
        with pytest.raises(TransferWriteError) as failed:
            events.send(eight_rows())
    error = failed.value
    assert (error.step, error.cause, error.database_code, error.transient) == (
        "lock", "lock_timeout", "55P03", True)
    assert events.rows() == 0 and events.progress() == {}
    events.send(eight_rows(), operation_id=error.operation_id, retry_failed=True)
    assert events.rows() == 8
