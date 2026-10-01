"""The public MetaTable client refreshes only an editable table snapshot."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from metatables import MetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session, catalog_session_factory
from metatables.api.app.main import app
from metatables.api.app.routes.table_introspection import (
    data_source_provider,
    physical_introspector,
)
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base
from metatables.api.backend.persistence.models import MetaTable as CatalogMetaTable


def test_client_introspection_checks_grant_and_persists_snapshot(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    environment_uid, user_uid, source_uid = (uuid4() for _ in range(3))
    with Session(engine) as session:
        catalog = CatalogRepository(session)
        pass
        table = catalog.register_table(
            TableRegistration(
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

        def get(self, uid, *, purpose="runtime"):
            self.calls += 1
            assert uid == source_uid
            return object()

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
        user_uid=user_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_introspector] = lambda: inspect_physical
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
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
