"""The public metadata patch stays inside the local table grant boundary."""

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
from api.backend.persistence.models import Base
from api.backend.persistence.models import MetaTable as StoredTable
from metatables import MetaTable


def test_public_patch_updates_metadata_and_honors_grant_revocation(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        catalog.set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        table = catalog.register_table(
            TableRegistration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=source_uid,
                physical_table_name="observations",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        table_uid = table.uid
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            principal_kind="user",
            principal_uid=user_uid,
            can_view=True,
            can_edit=True,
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
                classmethod(lambda cls, operation: {"organization_environment_uid": str(environment_uid)}),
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
            public = MetaTable(
                uid=str(table_uid),
                management_mode="external_registered",
                physical_table_name="observations",
            )
            changed = public.patch(
                identifier="observations_v2",
                namespace="Research",
                description="Fresh catalog description",
                labels=["reviewed"],
                protect_from_deletion=True,
            )
            assert changed.identifier == "observations_v2"
            assert changed.namespace == "research"
            assert changed.labels == ["reviewed"]
            assert changed.protect_from_deletion is True
            assert changed.physical_table_name == "observations"
            contract = {
                "physical": {"table_name": "observations"},
                "columns": [
                    {"name": "uid", "data_type": "uuid", "primary_key": True},
                    {"name": "reading", "data_type": "float64"},
                ],
                "indexes": [{"name": "reading_idx", "columns": ["reading"]}],
                "foreign_keys": [],
            }
            contract_changed = changed.patch(table_contract=contract)
            assert [column.name for column in contract_changed.columns] == ["uid", "reading"]
            assert contract_changed.table_contract["version"] == "relational-table.v1"
            assert len(contract_changed.indexes_meta) == 1
            with Session(engine) as session:
                stored = session.get(StoredTable, table_uid)
                assert stored.description == "Fresh catalog description"
                assert stored.protect_from_deletion is True
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.patch(
                f"/meta-tables/{table_uid}/", json={"description": "must not change"}
            )
            assert denied.status_code == 404
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid).description == "Fresh catalog description"
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()
