"""The public client sends bounded chunks under the update's edit grant."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables import TimeIndexTableUpdate
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes.update_chunk_insert import (
    data_source_provider,
    physical_chunk_writer,
)
from metatables.api.backend.backends.adapters.postgresql_time_index_write import (
    TimeIndexWriteSnapshot,
)
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, TimeIndexTable, UploadReceipt
from metatables.api.backend.persistence.updates import UpdateRepository


def test_public_chunk_upload_checks_edit_grant_and_ignores_client_stats(tmp_path, monkeypatch):
    from metatables.client import upload
    from metatables.client.transfer import DEFAULT_LIMITS
    from metatables.models import base
    monkeypatch.setattr(upload, "effective_transfer_limits", lambda cls: DEFAULT_LIMITS)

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
        table = repository.register_table(TableRegistration(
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
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user",
            principal_uid=user_uid,
            role="owner",
        )
        session.commit()

    class Sources:
        calls = 0

        def get(self, uid, ):
            assert uid == source_uid
            self.calls += 1
            return object()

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
        user_uid=user_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_chunk_writer] = lambda: physical_write
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
            monkeypatch.setattr(TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                upload, "data_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            frame = pd.DataFrame([
                {"observed_at": "2026-09-27T09:00:00Z", "asset_uid": "a", "value": 1},
                {"observed_at": "2026-09-27T10:00:00Z", "asset_uid": "a", "value": 2},
            ])
            operation_id = TimeIndexTableUpdate.post_data_frame_in_chunks(
                frame, chunk_size=1, table_update=SimpleNamespace(uid=str(update_uid)),
                index_names=["observed_at", "asset_uid"], time_index_name="observed_at",
            )
            assert [len(call["records"]) for call in written] == [1, 1]
            assert all(call["overwrite"] is False for call in written)
            # A lost response and a restarted client use the same retained key.
            TimeIndexTableUpdate.post_data_frame_in_chunks(
                frame, chunk_size=1, table_update=SimpleNamespace(uid=str(update_uid)),
                operation_id=operation_id,
            )
            assert len(written) == 2
            key = uuid5(UUID(operation_id), "rows-v1:0")
            status_path = f"/time-index-table-updates/{update_uid}/upload-receipts/{key}/"
            assert client.get(status_path).json()["status"] == "applied"
            assert client.post(status_path + "reconcile/", json={
                "outcome": "not_applied", "evidence": "Verified missing rows through the API"}).status_code == 403
            with Session(engine) as session:
                receipt = session.get(UploadReceipt, key)
                assert receipt.actor_uid == user_uid
                assert receipt.source_uid == source_uid

            with Session(engine) as session:
                assert session.get(TimeIndexTable, table_uid).index_stats["_GLOBAL_"]["max"] == "2026-09-27T10:00:00+00:00"
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    principal_kind="user", principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(f"/time-index-table-updates/{update_uid}/insert-data-into-table/", json={"data": "invalid"})
            assert denied.status_code == 404
            assert len(written) == 2
            assert sources.calls == 4
            assert client.get(status_path).status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
