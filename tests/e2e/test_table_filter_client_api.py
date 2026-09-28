"""The public table filter returns only locally visible catalog rows."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.backend.domain.catalog_rules import TableRegistration
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, MetaTableColumn
from metatables import MetaTable


def test_public_body_filter_hydrates_visible_tables_and_counts_before_page(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        catalog.set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        grants = GrantRepository(session)
        table_uids = {}
        for name in ("alpha_first", "alpha_second", "alpha_hidden"):
            table = catalog.register_table(
                TableRegistration(
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    data_source_uid=source_uid,
                    physical_table_name=name,
                    identifier=name,
                    management_mode="external_registered",
                    schema_management_mode="external_registered",
                    provisioning_status="active",
                )
            )
            table_uids[name] = table.uid
            if name != "alpha_hidden":
                grants.set_table_grant(
                    table_uid=table.uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
        for name, column_name in (
            ("alpha_first", "temperature"),
            ("alpha_second", "humidity"),
            ("alpha_hidden", "temperature_secret"),
        ):
            session.add(
                MetaTableColumn(
                    meta_table_uid=table_uids[name],
                    name=column_name,
                    data_type="float64",
                )
            )
        session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(MetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                MetaTable,
                "_sdk_owned_query_context",
                classmethod(
                    lambda cls, operation: {"organization_environment_uid": str(environment_uid)}
                ),
            )
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type,
                    urlsplit(url).path,
                    json=(payload or {}).get("json"),
                    params=(payload or {}).get("params"),
                ),
            )
            results = MetaTable.filter_by_body(identifier__contains="alpha")
            assert [item.identifier for item in results] == ["alpha_first", "alpha_second"]
            assert all(isinstance(item, MetaTable) for item in results)
            assert results[0].uid == str(table_uids["alpha_first"])
            assert results[0].data_source_uid == str(source_uid)
            assert results[0].data_source.uid == str(source_uid)
            assert results[0].organization_environment_uid == str(environment_uid)
            assert results[0].time_indexed is False
            column_results = MetaTable.column_search("temp")
            assert column_results["count"] == 1
            assert [item.uid for item in column_results["results"]] == [
                str(table_uids["alpha_first"])
            ]
            page = client.post(
                "/meta-tables/filter/",
                json={"identifier__contains": "alpha", "limit": 1, "offset": 1},
            )
            assert page.status_code == 200
            assert page.json()["count"] == 2
            assert len(page.json()["results"]) == 1
            assert page.json()["results"][0]["uid"] == str(table_uids["alpha_second"])
            assert client.post(
                "/meta-tables/filter/",
                json={
                    "identifier__contains": "alpha",
                    "organization_environment_uid": str(uuid4()),
                },
            ).status_code == 404
            with Session(engine) as session:
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uids["alpha_second"],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            assert [item.identifier for item in MetaTable.filter_by_body(identifier__contains="alpha")] == [
                "alpha_first"
            ]
            assert MetaTable.column_search("humid")["count"] == 0
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()
