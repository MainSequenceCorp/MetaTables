"""The mirrored public client sends bounded chunks under the update's edit grant."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.app.routes.update_chunk_insert import data_source_provider, physical_chunk_writer
from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.integrations.postgresql_time_index_write import TimeIndexWriteSnapshot
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, TimeIndexTable
from api.backend.persistence.updates import UpdateRepository
from metatables import TimeIndexTableUpdate


def test_public_chunk_upload_checks_edit_grant_and_ignores_client_stats(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        repository = CatalogRepository(session)
        repository.set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        table = repository.register_table(TableRegistration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            physical_table_name="observations",
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
            time_index=TimeIndexSpec(
                time_index_name="observed_at",
                index_names=("observed_at", "asset_uid"),
                columns_by_name={"observed_at": "timestamptz", "asset_uid": "text", "value": "integer"},
            ),
        ))
        update = UpdateRepository(session).register_update(
            output_table_uid=table.uid, update_hash="observations_v1", build_configuration={}
        )
        table_uid, update_uid = table.uid, update.uid
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid, organization_uid=organization_uid,
            environment_uid=environment_uid, principal_kind="user",
            principal_uid=user_uid, can_view=True, can_edit=True,
        )
        session.commit()

    class Sources:
        calls = 0

        def get(self, uid, *, organization_uid, environment_uid):
            assert (uid, organization_uid, environment_uid) == (
                source_uid, globals_organization_uid, globals_environment_uid
            )
            self.calls += 1
            return object()

    globals_organization_uid, globals_environment_uid = organization_uid, environment_uid
    sources = Sources()
    written = []

    def physical_write(**kwargs):
        written.append(kwargs)
        return TimeIndexWriteSnapshot(
            inserted_count=len(kwargs["records"]),
            multi_index_stats={
                "_GLOBAL_": {"min": "2026-09-27T09:00:00+00:00", "max": "2026-09-27T10:00:00+00:00"},
                "index_progress": {"a": "2026-09-27T10:00:00+00:00"},
                "index_min": {"a": "2026-09-27T09:00:00+00:00"},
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
    app.dependency_overrides[physical_chunk_writer] = lambda: physical_write
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                models, "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            frame = pd.DataFrame([
                {"observed_at": "2026-09-27T09:00:00Z", "asset_uid": "a", "value": 1},
                {"observed_at": "2026-09-27T10:00:00Z", "asset_uid": "a", "value": 2},
            ])
            TimeIndexTableUpdate.post_data_frame_in_chunks(
                frame, chunk_size=1, table_update=SimpleNamespace(uid=str(update_uid)),
                index_names=["observed_at", "asset_uid"], time_index_name="observed_at",
            )
            assert [len(call["records"]) for call in written] == [1, 1]
            assert all(call["overwrite"] is False for call in written)
            with Session(engine) as session:
                assert session.get(TimeIndexTable, table_uid).index_stats["_GLOBAL_"]["max"] == "2026-09-27T10:00:00+00:00"
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid, organization_uid=organization_uid,
                    environment_uid=environment_uid, principal_kind="user", principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(f"/time-index-table-updates/{update_uid}/insert-data-into-table/", json={"data": "invalid"})
            assert denied.status_code == 404
            assert len(written) == 2
            assert sources.calls == 2
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
