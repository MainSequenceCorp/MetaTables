"""The public suffix-delete client uses an editable local table and saves new stats."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.app.routes.time_index_delete import data_source_provider, physical_time_index_deleter
from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.integrations.postgresql_time_index_delete import TimeIndexDeleteSnapshot
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, TimeIndexTable
from metatables import TimeIndexMetaTable


def test_public_delete_after_date_replaces_stats_and_checks_edit_grant(tmp_path, monkeypatch):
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
                time_index=TimeIndexSpec(
                    time_index_name="observed_at",
                    index_names=("observed_at",),
                    columns_by_name={"observed_at": "datetime"},
                ),
            )
        )
        table_uid = table.uid
        session.get(TimeIndexTable, table_uid).index_stats = {
            "_GLOBAL_": {"max": "2026-09-29T00:00:00+00:00"}
        }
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

    class Sources:
        calls = 0

        def get(self, uid, **_kwargs):
            assert uid == source_uid
            self.calls += 1
            return object()

    sources = Sources()
    physical_calls = []

    def physical_delete(**kwargs):
        physical_calls.append(kwargs)
        return TimeIndexDeleteSnapshot(
            deleted_count=2,
            table_empty=False,
            multi_index_stats={
                "_GLOBAL_": {"min": "2026-09-26T00:00:00+00:00",
                             "max": "2026-09-27T00:00:00+00:00"},
                "index_progress": {}, "index_min": {},
            },
        )

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_time_index_deleter] = lambda: physical_delete
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(TimeIndexMetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(
                TimeIndexMetaTable, "build_session", classmethod(lambda cls: object())
            )
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            public = TimeIndexMetaTable(
                uid=str(table_uid), management_mode="external_registered",
                physical_table_name="observations",
            )
            result = public.delete_after_date("2026-09-28T00:00:00+00:00")
            assert result["deleted_count"] == 2
            assert physical_calls[0]["after_date"] == "2026-09-28T00:00:00+00:00"
            with Session(engine) as session:
                assert session.get(TimeIndexTable, table_uid).index_stats["_GLOBAL_"]["max"] == (
                    "2026-09-27T00:00:00+00:00"
                )
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(
                f"/time-index-meta-tables/{table_uid}/delete-after-date/",
                json={"after_date": "2026-09-28T00:00:00+00:00"},
            )
            assert denied.status_code == 404
            assert sources.calls == 1
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
