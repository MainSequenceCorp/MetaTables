"""Public time-index reads resolve only a locally visible output table."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.app.routes.time_index_reads import data_source_provider, physical_time_index_reader
from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base
from api.backend.persistence.updates import UpdateRepository
from metatables import TimeIndexMetaTable


def test_public_time_index_reads_use_visible_table_and_update(tmp_path, monkeypatch):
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
                    index_names=("observed_at", "asset_uid"),
                    columns_by_name={"observed_at": "datetime", "asset_uid": "string"},
                ),
            )
        )
        update = UpdateRepository(session).register_update(
            output_table_uid=table.uid,
            update_hash="observations_v1",
            build_configuration={
                "configuration_schema_version": 2,
                "table_updater_class_import_path": {
                    "module": "example", "qualname": "Observations"
                },
            },
        )
        table_uid, update_uid = table.uid, update.uid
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
            can_edit=False,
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

    def physical_read(**kwargs):
        physical_calls.append(kwargs)
        row = {"observed_at": "2026-09-27T10:00:00+00:00", "asset_uid": "asset-a"}
        if kwargs["latest"]:
            return [row]
        return {
            "results": [row], "limit": kwargs["limit"], "offset": kwargs["offset"],
            "returned_count": 1, "next_offset": None,
        }

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_time_index_reader] = lambda: physical_read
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
                    r_type, urlsplit(url).path, json=(payload or {}).get("json"),
                    params=(payload or {}).get("params"),
                ),
            )
            public = TimeIndexMetaTable(
                uid=str(table_uid),
                management_mode="external_registered",
                physical_table_name="observations",
                time_indexed_profile={
                    "time_index_name": "observed_at",
                    "index_names": ["observed_at", "asset_uid"],
                    "column_dtypes_map": {"observed_at": "datetime", "asset_uid": "string"},
                },
            )
            latest = public.get_last_observation(index_coordinates=[{"asset_uid": "asset-a"}])
            assert len(latest) == 1
            assert latest.index[0][1] == "asset-a"
            assert physical_calls[-1]["index_coordinates"] == [{"asset_uid": "asset-a"}]
            rows = public.get_data_between_dates_from_api(
                dimension_filters={"asset_uid": ["asset-a"]}
            )
            assert len(rows) == 1
            from_update, output = TimeIndexMetaTable.get_data_between_dates_from_table_update(
                str(update_uid)
            )
            assert len(from_update) == 1
            assert output.uid == str(table_uid)
            with Session(engine) as session:
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(
                f"/time-index-meta-tables/{table_uid}/get-last-observation/", json={}
            )
            assert denied.status_code == 404
            assert sources.calls == 3
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
