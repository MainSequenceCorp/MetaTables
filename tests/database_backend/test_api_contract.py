"""The Python compiler's wire payload executes through the actual API routes."""

from uuid import UUID

import sqlalchemy as sa

from metatables.api.backend.persistence.models import MetaTable
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.models.base import _strip_client_metadata


def test_external_registration_compiled_crud_and_unregistration(
    api_client, source, physical_table, backend
):
    http = api_client.http
    response = http.post(
        "/meta-tables/register/",
        json=dict(
            data_source_uid=str(source.uid),
            management_mode="external_registered",
            physical_schema=source.connection.default_schema,
            physical_table_name=physical_table.name,
            table_contract=dict(
                columns=[
                    dict(name="at", data_type="datetime", nullable=False, primary_key=True),
                    dict(name="symbol", data_type="string", nullable=False, primary_key=True),
                    dict(name="value", data_type="float64", nullable=True),
                ]
            ),
        ),
    )
    assert response.status_code == 201, response.text
    uid = response.json()["uid"]
    from datetime import datetime, timezone

    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def execute(statement, operation, access="write"):
        payload = compile_sqlalchemy_statement(
            statement,
            operation=operation,
            dialect=backend.descriptor.dialect,
            data_source_uid=str(source.uid),
        )
        response = http.post(
            "/meta-tables/execute-operation/",
            json=_strip_client_metadata(payload.model_dump(mode="json", exclude_none=True)),
        )
        assert response.status_code == 200, response.text
        return response.json()

    execute(physical_table.insert().values(at=instant, symbol="A", value=1), "insert")
    execute(physical_table.update().where(physical_table.c.symbol == "A").values(value=2), "update")
    result = execute(sa.select(physical_table).where(physical_table.c.value == 2), "select", "read")
    assert len(result["rows"]) == 1 and result["rows"][0]["symbol"] == "A"
    from metatables.compiled_sql.v1 import dialect_upsert

    execute(
        dialect_upsert(
            physical_table,
            dict(at=instant, symbol="A", value=3),
            key_columns=["at", "symbol"],
            dialect=backend.descriptor.dialect,
        ),
        "upsert",
    )
    assert execute(sa.select(physical_table), "select", "read")["rows"][0]["value"] == 3
    execute(physical_table.delete().where(physical_table.c.symbol == "A"), "delete")
    assert not execute(sa.select(physical_table), "select", "read")["rows"]
    response = http.delete(f"/meta-tables/{uid}/")
    assert response.status_code == 204, response.text
    # External ownership is preserved by catalog unregistration.
    assert backend.tables.introspect(
        physical_schema=source.connection.default_schema, physical_table_name=physical_table.name
    )
    with api_client.factory() as session:
        assert session.get(MetaTable, UUID(uid)) is None


def test_managed_creation_and_protected_deletion(api_client, source, backend):
    http = api_client.http
    contract = dict(
        columns=[
            dict(name="id", data_type="uuid", primary_key=True, nullable=False),
            dict(name="name", data_type="string", backend_type="varchar(40)", nullable=False),
            dict(name="payload", data_type="json", nullable=True),
        ]
    )
    response = http.post(
        "/meta-tables/register/",
        json=dict(
            data_source_uid=str(source.uid),
            management_mode="platform_managed",
            table_contract=contract,
            identifier="managed_contract",
        ),
    )
    if source.class_type == "sqlite":
        # Existing SQLite ownership contract uses approved application migrations.
        assert (
            response.status_code == 409 and response.json()["detail"] == "sqlite_requires_alembic"
        )
        return
    assert response.status_code == 201, response.text
    table = response.json()
    assert table["provisioning_status"] == "active"
    uid = table["uid"]
    metadata = sa.MetaData()
    sql_table = sa.Table(
        table["physical_table_name"],
        metadata,
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("name", sa.String(40)),
        sa.Column("payload", sa.JSON),
        schema=table["physical_schema"],
    )
    from uuid import uuid4

    value = uuid4()
    payload = compile_sqlalchemy_statement(
        sql_table.insert().values(id=value, name="test", payload={"count": 2}),
        operation="insert",
        dialect=backend.descriptor.dialect,
        data_source_uid=str(source.uid),
    )
    response = http.post(
        "/meta-tables/execute-operation/",
        json=_strip_client_metadata(payload.model_dump(mode="json", exclude_none=True)),
    )
    assert response.status_code == 200, response.text
    assert (
        http.patch(f"/meta-tables/{uid}/", json={"protect_from_deletion": True}).status_code == 200
    )
    assert http.delete(f"/meta-tables/{uid}/").status_code == 409
    assert (
        http.patch(f"/meta-tables/{uid}/", json={"protect_from_deletion": False}).status_code == 200
    )
    assert http.delete(f"/meta-tables/{uid}/").status_code == 204


def test_external_view_registration_is_rejected_without_changing_view(
    api_client, source, engine, physical_table, backend
):
    view = sa.Table("external_observations_view", sa.MetaData(), schema=physical_table.schema)
    formatter = engine.dialect.identifier_preparer
    view_name = formatter.format_table(view)
    table_name = formatter.format_table(physical_table)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"CREATE VIEW {view_name} AS SELECT at, symbol, value FROM {table_name}"
        )
    response = api_client.http.post(
        "/meta-tables/register/",
        json=dict(
            data_source_uid=str(source.uid),
            management_mode="external_registered",
            physical_schema=source.connection.default_schema,
            physical_table_name=view.name,
            table_contract=dict(
                columns=[
                    dict(name="at", data_type="datetime"),
                    dict(name="symbol", data_type="string"),
                    dict(name="value", data_type="float64"),
                ]
            ),
        ),
    )
    assert response.status_code == 422, response.text
    assert view.name in sa.inspect(engine).get_view_names(schema=physical_table.schema)
