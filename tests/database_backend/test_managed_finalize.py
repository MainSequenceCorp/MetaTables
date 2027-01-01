"""Other requests keep reading and writing while a finalization inspects its tables (MetaTables #206)."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import sqlalchemy as sa

from metatables.api.app.routes import managed_finalize
from metatables.api.backend.backends.operations import introspect_physical_tables
from metatables.api.backend.backends.registry import engine_descriptor
from metatables.api.backend.persistence.database import catalog_migration_connection
from metatables.api.backend.persistence.models import MetaTable

WAIT = 15  # seconds before a blocked request fails the test


def test_unrelated_reads_and_writes_progress_during_a_slow_inspection(api_client, engine, source):
    schema = None if source.class_type == "sqlite" else source.connection.default_schema
    metadata, uids = sa.MetaData(), {name: uuid4() for name in ("finalize_version", "finalize_a", "finalize_b")}
    for name in uids:
        sa.Table(name, metadata, sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
                 sa.Column("value", sa.Integer), schema=schema)
    with catalog_migration_connection(engine) as connection:
        metadata.create_all(connection)
        for table in metadata.sorted_tables:
            connection.execute(table.insert(), dict(id=1, value=0))
    with api_client.factory() as session:
        for name, uid in uids.items():
            # A provider's own tables point at its version table, which callers cannot write.
            root = None if name == "finalize_version" else uids["finalize_version"]
            session.add(MetaTable(
                uid=uid, data_source_uid=source.uid, physical_schema=schema or "public",
                physical_table_name=name, kind="relational", management_mode="platform_managed",
                schema_management_mode="alembic_managed", provisioning_status="reserved",
                protect_from_deletion=True, alembic_version_meta_table_uid=root,
                migration_provider_key="example:data", migration_package="example", migration_namespace="data",
                table_contract={"physical": {}, "columns": [{"name": "id", "data_type": "integer"}],
                                "indexes": [], "foreign_keys": []}))
            session.flush()
        session.commit()

    def finalize(name):
        return api_client.http.post("/meta-tables/finalize-managed/", json={
            "meta_table_uids": [str(uids[name])], "migration_provider_key": "example:data",
            "alembic_version_meta_table_uid": str(uids["finalize_version"])})

    def read():
        response = api_client.http.post("/meta-tables/run-query/", json={
            "data_source_uid": str(source.uid), "sql": "SELECT value FROM finalize_a WHERE id = 1"})
        assert response.status_code == 200, response.text
        return response.json()["results"]

    descriptor = engine_descriptor(source.class_type)

    def write(value):
        response = api_client.http.post("/meta-tables/execute-operation/", json={
            "data_source_uid": str(source.uid), "dialect": descriptor.dialect, "operation": "update",
            "statement": {"sql": f"UPDATE finalize_a SET value = {value} WHERE id = 1",
                          "paramstyle": descriptor.paramstyle}})
        assert response.status_code == 200, response.text

    response = finalize("finalize_a")
    assert response.status_code == 200, response.text
    write(0)  # the caller's first write and first read store its roles
    assert read() == [{"value": 0}]

    entered, proceed = Event(), Event()

    def inspect(**command):
        entered.set()
        assert proceed.wait(4 * WAIT)
        return introspect_physical_tables(**command)

    api_client.app.dependency_overrides[
        managed_finalize.physical_finalization_introspector] = lambda: inspect
    # SQLite has one writer, which its inspection is: only the results are checked there.
    concurrent = source.class_type != "sqlite"
    with ThreadPoolExecutor(3) as threads:
        for value, metadata_state in enumerate(("reserved", "unchanged", "changed"), start=1):
            if metadata_state == "changed":
                table = "finalize_b" if schema is None else f"{schema}.finalize_b"
                with catalog_migration_connection(engine) as connection:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD extra INTEGER")
            entered.clear()
            proceed.clear()
            try:
                finalizing = threads.submit(finalize, "finalize_b")
                assert entered.wait(WAIT)
                if concurrent:
                    threads.submit(write, value).result(WAIT)
                    assert threads.submit(read).result(WAIT) == [{"value": value}], metadata_state
                    assert not finalizing.done()
            finally:
                proceed.set()
            response = finalizing.result(2 * WAIT)
            assert response.status_code == 200, (metadata_state, response.text)
    with api_client.factory() as session:
        snapshot = session.get(MetaTable, uids["finalize_b"]).introspection_snapshot
    assert [column["name"] for column in snapshot["columns"]] == ["id", "value", "extra"]
