"""Table statistics retain stored values and enforce the shared read boundary."""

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
from metatables.api.backend.persistence.models import Base, TimeIndexTable


@pytest.fixture(params=[
    "/meta-tables/{uid}/stats",
    "/meta-tables/{uid}/stats/",
    "/time-index-meta-tables/{uid}/get-stats/",
])
def table_stats_api(request, tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid, source_uid = uuid4(), uuid4()
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        tables = {}
        for name in ("visible", "hidden", "relational"):
            table = catalog.register_table(TableRegistration(
                data_source_uid=source_uid,
                physical_table_name=name,
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                time_index=None if name == "relational" else TimeIndexSpec(
                    time_index_name="observed_at",
                    index_names=("observed_at", "asset"),
                    columns_by_name={"observed_at": "datetime", "asset": "string"},
                ),
            ))
            tables[name] = table.uid
            if name != "hidden":
                GrantRepository(session).set_table_grant(
                    table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                    can_view=True, can_edit=False,
                )
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig(local_mode=False))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user_uid)
    # This test uses its own catalog and no running deployment or SDK session.
    with TestClient(app) as http:
        try:
            yield SimpleNamespace(
                http=http, app=app, engine=engine, user_uid=user_uid, tables=tables,
                path=lambda uid: request.param.format(uid=uid),
            )
        finally:
            engine.dispose()


@pytest.mark.parametrize("nested", [False, True])
def test_stats_preserve_all_stored_keys_and_do_not_write(table_stats_api, nested):
    f = table_stats_api
    multi_index = {
        "_GLOBAL_": {"min": "2026-01-01T00:00:00Z", "max": "2026-09-29T00:00:00Z"},
        "index_progress": {"SPY": {"NYSE": "2026-09-29T00:00:00Z"}},
        "index_min": {"SPY": {"NYSE": "2026-01-01T00:00:00Z"}},
        "max_per_asset_symbol": {"SPY": "2026-09-29T00:00:00Z"},
    }
    columns = {"price": {"SPY": {"NYSE": {"min": 10, "max": 20}}}}
    stored = {"multi_index_stats": multi_index} if nested else dict(multi_index)
    stored["multi_index_column_stats"] = columns
    with Session(f.engine) as session:
        session.get(TimeIndexTable, f.tables["visible"]).index_stats = stored
        session.commit()

    response = f.http.get(f.path(f.tables["visible"]), follow_redirects=False)
    assert response.status_code == 200
    assert response.json() == {
        "multi_index_stats": multi_index,
        "multi_index_column_stats": columns,
    }
    with Session(f.engine) as session:
        assert session.get(TimeIndexTable, f.tables["visible"]).index_stats == stored


@pytest.mark.parametrize("stored,expected", [
    ({}, {"multi_index_stats": None, "multi_index_column_stats": None}),
    ({"multi_index_stats": {}, "multi_index_column_stats": {}},
     {"multi_index_stats": {}, "multi_index_column_stats": {}}),
    ({"multi_index_stats": None, "multi_index_column_stats": None},
     {"multi_index_stats": None, "multi_index_column_stats": None}),
])
def test_stats_distinguish_missing_and_explicit_empty_values(table_stats_api, stored, expected):
    f = table_stats_api
    with Session(f.engine) as session:
        session.get(TimeIndexTable, f.tables["visible"]).index_stats = stored
        session.commit()
    response = f.http.get(f.path(f.tables["visible"]))
    assert response.status_code == 200
    assert response.json() == expected


def test_stats_hide_missing_relational_and_revoked_tables(table_stats_api):
    f = table_stats_api
    for uid in (uuid4(), f.tables["hidden"], f.tables["relational"]):
        response = f.http.get(f.path(uid))
        assert response.status_code == 404
        assert response.json() == {"detail": "TimeIndexMetaTable not found."}
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(
            table_uid=f.tables["visible"], principal_kind="user", principal_uid=f.user_uid,
        )
        session.commit()
    assert f.http.get(f.path(f.tables["visible"])).status_code == 404


def test_stats_require_authentication_and_validate_uid(table_stats_api):
    f = table_stats_api
    assert f.http.get(f.path("invalid-uid")).status_code == 422
    f.app.dependency_overrides.pop(admit_request)
    response = f.http.get(f.path(f.tables["visible"]))
    assert response.status_code == 401
    assert response.json() == {"detail": "Caller assertion is required."}
