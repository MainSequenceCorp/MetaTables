"""The public MetaTable client refreshes only an editable table snapshot."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session, catalog_session_factory
from api.app.main import app
from api.app.routes.table_introspection import data_source_provider, physical_introspector
from api.backend.domain.catalog_rules import TableRegistration
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base
from api.backend.persistence.models import MetaTable as CatalogMetaTable
from metatables import MetaTable


def test_client_introspection_checks_grant_and_persists_snapshot(tmp_path, monkeypatch):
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
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            principal_kind="user",
            principal_uid=user_uid,
            can_view=True,
            can_edit=False,
        )
        session.commit()

    def session_override():
        with Session(engine) as session:
            yield session

    class Sources:
        calls = 0

        def get(self, uid, *, organization_uid, environment_uid):
            self.calls += 1
            assert (uid, organization_uid, environment_uid) == (
                source_uid, expected_organization_uid, expected_environment_uid
            )
            return object()

    expected_organization_uid = organization_uid
    expected_environment_uid = environment_uid
    sources = Sources()
    physical_calls = []

    def inspect_physical(**kwargs):
        physical_calls.append(kwargs)
        return {
            "dialect": "postgresql",
            "schema_name": "public",
            "table_name": "observations",
            "columns": [{"name": "value", "data_type": "integer"}],
            "indexes": [],
            "constraints": [],
        }

    app.dependency_overrides[catalog_session] = session_override
    app.dependency_overrides[catalog_session_factory] = lambda: sessionmaker(engine)
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_introspector] = lambda: inspect_physical
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(MetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            path = f"/meta-tables/{table_uid}/introspect/"
            assert client.post(path).status_code == 404
            assert sources.calls == 0
            with Session(engine) as session:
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
            public_table = MetaTable(
                uid=str(table_uid),
                management_mode="external_registered",
                physical_table_name="observations",
            )
            result = public_table.introspect()
            assert result["ok"] is True
            assert result["meta_table_uid"] == str(table_uid)
            assert result["introspection_snapshot"] == public_table.introspection_snapshot
            assert sources.calls == 1
            assert physical_calls[0]["physical_table_name"] == "observations"
            with Session(engine) as session:
                assert session.get(CatalogMetaTable, table_uid).introspection_snapshot == result[
                    "introspection_snapshot"
                ]
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            assert client.post(path).status_code == 404
            assert sources.calls == 1
    finally:
        for dependency in (
            catalog_session, catalog_session_factory, admit_request,
            data_source_provider, physical_introspector,
        ):
            app.dependency_overrides.pop(dependency, None)
        engine.dispose()
