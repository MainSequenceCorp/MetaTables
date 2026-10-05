"""Search documents use current catalog metadata and the shared read boundary."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, MetaTable


@pytest.fixture(params=[
    "/meta-tables/{uid}/search-document/",
    "/meta-tables/{uid}/search-document",
    "/time-index-meta-tables/{uid}/search-document/",
    "/time-index-meta-tables/{uid}/search-document",
])
def description_api(request, tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid, source_uid = uuid4(), uuid4()
    tables = {}
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        namespace, _ = catalog.get_or_create_namespace(name="market")
        for name in ("asset", "hidden_asset"):
            table = catalog.register_table(TableRegistration(
                data_source_uid=source_uid, physical_table_name=name,
                management_mode="external_registered",
                schema_management_mode="external_registered", provisioning_status="active",
                table_contract={"physical": {"table_name": name}, "columns": [
                    {"name": "symbol", "data_type": "string", "primary_key": True, "nullable": False},
                ]},
            ))
            tables[name] = table.uid
        contract = {
            "columns": [
                {"name": "observed_at", "data_type": "datetime"},
                {"name": "symbol", "data_type": "string"},
                {"name": "close", "data_type": "float64", "description": "Recorded closing price", "label": "Close"},
            ],
            "indexes": [{"name": "price_identity", "columns": ["observed_at", "symbol"], "unique": True}],
            "foreign_keys": [
                {"name": f"fk_{name}", "source_columns": ["symbol"],
                 "target_meta_table_uid": str(uid), "target_columns": ["symbol"]}
                for name, uid in tables.items()
            ],
        }
        for name in ("prices", "hidden", "relational"):
            table = catalog.register_table(TableRegistration(
                data_source_uid=source_uid, physical_table_name=name,
                identifier=f"market.{name}", namespace_uid=namespace.uid,
                description="Daily recorded closing prices",
                management_mode="external_registered",
                schema_management_mode="external_registered", provisioning_status="active",
                table_contract=dict(contract, physical={"table_name": name}),
                time_index=None if name == "relational" else TimeIndexSpec(
                    time_index_name="observed_at", index_names=("observed_at", "symbol"),
                    columns_by_name={"observed_at": "datetime", "symbol": "string"},
                ),
            ))
            tables[name] = table.uid
        for name in ("prices", "asset", "relational"):
            GrantRepository(session).set_table_grant(
                table_uid=tables[name], principal_kind="user", principal_uid=user_uid,
                can_view=True, can_edit=False,
            )
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig(local_mode=False))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user_uid)
    try:
        with TestClient(app) as http:
            yield SimpleNamespace(
                http=http, app=app, engine=engine, tables=tables, user_uid=user_uid,
                path=lambda uid: request.param.format(uid=uid),
                time_index_alias=request.param.startswith("/time-index-meta-tables"),
            )
    finally:
        engine.dispose()


def test_document_uses_live_metadata_without_mutating_catalog(description_api):
    f = description_api
    with Session(f.engine) as session:
        row = session.get(MetaTable, f.tables["prices"])
        before = (row.table_contract, row.description, row.updated_at)
    response = f.http.get(f.path(f.tables["prices"]), follow_redirects=False)
    assert response.status_code == 200, response.text
    content = response.json()["content"]
    for value in ("# Table", "Identifier: market.prices", "Description: Daily recorded closing prices",
                  "# Namespace", "Name: market", "close (float64): Close. Recorded closing price."):
        assert value in content
    # The document never names another table, visible or hidden (ADR 0018).
    for value in ("fk_asset", "fk_hidden_asset", "hidden_asset", str(f.tables["asset"]),
                  str(f.tables["hidden_asset"])):
        assert value not in content
    with Session(f.engine) as session:
        row = session.get(MetaTable, f.tables["prices"])
        assert (row.table_contract, row.description, row.updated_at) == before
        row.description = "Corrected catalog description"
        session.commit()
    assert "Corrected catalog description" in f.http.get(f.path(f.tables["prices"])).json()["content"]


def test_document_requires_visible_table_and_revocation_takes_effect(description_api):
    f = description_api
    for uid in (uuid4(), f.tables["hidden"]):
        assert f.http.get(f.path(uid)).status_code == 404
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(
            table_uid=f.tables["prices"], principal_kind="user", principal_uid=f.user_uid,
        )
        session.commit()
    assert f.http.get(f.path(f.tables["prices"])).status_code == 404


def test_description_inherits_for_time_index_tables_only(description_api):
    f = description_api
    response = f.http.get(f.path(f.tables["relational"]))
    assert response.status_code == (404 if f.time_index_alias else 200)


def test_document_requires_authenticated_caller_and_valid_uid(description_api):
    f = description_api
    assert f.http.get(f.path("invalid-uid")).status_code == 422
    f.app.dependency_overrides.pop(admit_request)
    assert f.http.get(f.path(f.tables["prices"])).status_code == 401
