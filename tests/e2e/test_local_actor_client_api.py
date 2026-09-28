"""The public client reaches a grant-filtered FastAPI route without Django lookup."""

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
from api.backend.persistence.models import Base, MetaTableForeignKey
from metatables import MetaTable


def test_client_detail_validation_uses_local_member_and_revocation(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, team_uid = (uuid4() for _ in range(4))
    data_source_uid = uuid4()
    contract = {
        "version": "relational-table.v1",
        "physical": {"schema": "analytics", "table_name": "orders"},
        "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
    }
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        catalog.set_environment_protection(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            protected=False,
        )
        members = ActorMembershipRepository(session)
        members.set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        members.set_team(
            organization_uid=organization_uid, team_uid=team_uid, active=True
        )
        members.set_team_membership(
            organization_uid=organization_uid,
            team_uid=team_uid,
            user_uid=user_uid,
            member=True,
        )
        table = catalog.register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=data_source_uid,
                physical_table_name="orders",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                table_contract=contract,
            )
        )
        table_uid = table.uid
        hidden_source = catalog.register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=data_source_uid,
                physical_table_name="order_lines",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        hidden_source_uid = hidden_source.uid
        session.add(
            MetaTableForeignKey(
                source_table_uid=hidden_source_uid,
                target_table_uid=table_uid,
                name="fk_order_lines_orders",
                source_columns=["order_uid"],
                target_columns=["uid"],
                on_delete="restrict",
                contract_fragment={},
            )
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            principal_kind="team",
            principal_uid=team_uid,
            can_view=True,
            can_edit=False,
        )
        session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid,
        environment_uid=environment_uid,
    )
    try:
        with TestClient(app) as client:
            def in_process_request(*, s, loaders, r_type, url, payload, time_out):
                return client.request(
                    r_type,
                    urlsplit(url).path,
                    json=payload.get("json"),
                    params=payload.get("params"),
                )

            monkeypatch.setattr(MetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(models, "make_request", in_process_request)
            public_table = MetaTable(
                uid=str(table_uid),
                management_mode="external_registered",
                physical_table_name="orders",
            )
            response = public_table.validate_existing_contract(table_contract=contract)
            assert response["meta_table_uid"] == str(table_uid)
            assert response["normalized_contract"]["physical"]["table_name"] == "orders"
            graph = public_table.get_schema_graph(depth=9, include_incoming=True)
            assert graph["root_uid"] == str(table_uid)
            assert graph["depth"] == 5
            assert graph["include_incoming"] is True
            assert [node["uid"] for node in graph["nodes"]] == [str(table_uid)]
            assert graph["edges"] == []

            with Session(engine) as session:
                GrantRepository(session).set_table_grant(
                    table_uid=hidden_source_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                    can_view=True,
                    can_edit=False,
                )
                session.commit()
            visible_graph = public_table.get_schema_graph(include_incoming=True)
            assert {node["uid"] for node in visible_graph["nodes"]} == {
                str(table_uid),
                str(hidden_source_uid),
            }
            assert visible_graph["edges"][0]["source_uid"] == str(hidden_source_uid)
            with Session(engine) as session:
                GrantRepository(session).revoke_table_grant(
                    table_uid=hidden_source_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            assert public_table.get_schema_graph(include_incoming=True)["edges"] == []

            with Session(engine) as session:
                ActorMembershipRepository(session).set_team_membership(
                    organization_uid=organization_uid,
                    team_uid=team_uid,
                    user_uid=user_uid,
                    member=False,
                )
                session.commit()
            denied = client.post(
                f"/meta-tables/{table_uid}/validate-contract",
                json={"table_contract": contract},
            )
            assert denied.status_code == 404
            assert client.get(f"/meta-tables/{table_uid}/schema-graph").status_code == 404

            with Session(engine) as session:
                ActorMembershipRepository(session).set_organization_member(
                    organization_uid=organization_uid, user_uid=user_uid, active=False
                )
                session.commit()
            assert client.post(
                f"/meta-tables/{table_uid}/validate-contract",
                json={"table_contract": contract},
            ).status_code == 403
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()
