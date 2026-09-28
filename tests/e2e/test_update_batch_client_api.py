"""The public updater batch method reaches one atomic, grant-filtered route."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, UpdateDetails
from api.backend.persistence.updates import UpdateRepository
from metatables import TimeIndexTableUpdate


def test_public_update_batch_is_atomic_and_rechecks_grants(tmp_path, monkeypatch):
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
        update_uids = []
        table_uids = []
        for name in ("alpha", "beta"):
            table = catalog.register_table(
                TableRegistration(
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    data_source_uid=source_uid,
                    physical_table_name=name,
                    management_mode="external_registered",
                    schema_management_mode="external_registered",
                    provisioning_status="active",
                    time_index=TimeIndexSpec(
                        time_index_name="observed_at",
                        index_names=("observed_at",),
                        columns_by_name={"observed_at": "timestamptz"},
                    ),
                )
            )
            update = UpdateRepository(session).register_update(
                output_table_uid=table.uid,
                update_hash=name,
                build_configuration={
                    "configuration_schema_version": 2,
                    "table_updater_class_import_path": {
                        "module": "example", "qualname": name
                    },
                },
            )
            GrantRepository(session).set_table_grant(
                table_uid=table.uid,
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                principal_kind="user",
                principal_uid=user_uid,
                can_view=True,
                can_edit=True,
            )
            update_uids.append(update.uid)
            table_uids.append(table.uid)
        session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    nodes = [
        {"uid": str(uid), "node_type": "time_index_table_update", "update_hash": name,
         "physical_table_name": name}
        for uid, name in zip(update_uids, ("alpha", "beta"))
    ]
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(
                TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object())
            )
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            result = TimeIndexTableUpdate.get_table_updates_and_set_updates(
                update_nodes=nodes,
                update_details_kwargs={"active_update_status": "Q"},
                update_priority_dict={str(update_uids[0]): 7, str(update_uids[1]): 3},
            )
            assert len(result.table_updates) == 2
            assert result.state_data[str(update_uids[0])].update_priority == 7
            assert result.state_data[str(update_uids[1])].update_priority == 3
            assert result.time_indexed_profile_map[str(update_uids[0])].time_index_name == "observed_at"
            with Session(engine) as session:
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uids[1],
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(
                "/time-index-table-updates/get-table-updates-and-set-updates/",
                json={"update_nodes": nodes, "update_details_kwargs": {},
                      "update_priority_dict": {str(update_uids[0]): 99}},
            )
            assert denied.status_code == 404
            with Session(engine) as session:
                assert session.get(UpdateDetails, update_uids[0]).update_priority == 7
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
