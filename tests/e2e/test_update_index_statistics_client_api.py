"""The public update client refreshes physical index maxima under a local grant."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables import TimeIndexTableUpdate
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes.update_index_statistics import (
    data_source_provider,
    physical_index_statistics_reader,
)
from metatables.api.backend.backends.adapters.postgresql_time_index_stats import (
    PhysicalIndexStatistics,
)
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, TimeIndexTable


def test_public_client_refreshes_index_time_and_denies_revoked_actor(tmp_path, monkeypatch):
    from metatables import models

    # This test covers the client wire and catalog admission with a fake physical
    # source. Real database caller admission is exercised by the engine matrix.
    monkeypatch.setattr("metatables.api.backend.backends.operations.caller_table_source",
                        lambda source, session, actor, **kwargs: source)

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    environment_uid, user_uid, source_uid = (uuid4() for _ in range(3))
    with Session(engine) as session:
        repository = CatalogRepository(session)
        pass
        table = repository.register_table(
            TableRegistration(
                data_source_uid=source_uid,
                physical_table_name="observations",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
                time_index=TimeIndexSpec(
                    time_index_name="observed_at",
                    index_names=("observed_at", "asset_uid"),
                    columns_by_name={"observed_at": "timestamptz", "asset_uid": "text"},
                ),
            )
        )
        table_uid = table.uid
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user",
            principal_uid=user_uid,
            can_view=True,
            can_edit=True,
        )
        session.commit()

    class SourceProvider:
        calls = 0

        def get(self, uid, ):
            assert uid == source_uid
            self.calls += 1
            return object()

        def close(self):
            pass

    provider = SourceProvider()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: provider
    app.dependency_overrides[physical_index_statistics_reader] = lambda: (
        lambda **_kwargs: PhysicalIndexStatistics(
            global_max="2026-09-27T10:00:00+00:00",
            coordinate_max={"asset-a": "2026-09-27T10:00:00+00:00"},
        )
    )
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
            monkeypatch.setattr(
                TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object())
            )
            monkeypatch.setattr(
                models,
                "data_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            response = TimeIndexTableUpdate.set_last_update_index_time(
                {"uid": str(table_uid)}
            )
            assert response.status_code == 200
            assert response.json()["output_table_uid"] == str(table_uid)
            with Session(engine) as session:
                stats = session.get(TimeIndexTable, table_uid).index_stats
                assert stats["_GLOBAL_"]["max"] == "2026-09-27T10:00:00+00:00"
                assert stats["index_progress"]["asset-a"] == "2026-09-27T10:00:00+00:00"
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.get(
                f"/time-index-table-updates/{table_uid}/set-last-update-index-time/"
            )
            assert denied.status_code == 404
            assert provider.calls == 1
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
