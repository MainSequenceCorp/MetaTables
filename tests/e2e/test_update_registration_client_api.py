"""The mirrored update-registration client reaches the local catalog."""

from __future__ import annotations

from types import SimpleNamespace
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
from api.backend.persistence.models import Base, UpdateNode
from metatables import TimeIndexTableUpdate


def test_update_get_or_create_is_idempotent_and_revocation_is_immediate(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid, branch_uid = (
        uuid4() for _ in range(5)
    )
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
                    columns_by_name={"observed_at": "timestamptz"},
                ),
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
            monkeypatch.setattr(TimeIndexTableUpdate, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(
                TimeIndexTableUpdate, "build_session", classmethod(lambda cls: object())
            )
            monkeypatch.setattr(
                models,
                "require_code_repository_branch_context",
                lambda operation: SimpleNamespace(code_repository_branch_uid=str(branch_uid)),
            )
            monkeypatch.setattr(
                models,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            payload = {
                "output_table_uid": str(table_uid),
                "update_hash": "observations_v1",
                "table_updater_source_code": "updaters/observations.py",
                "build_configuration": {
                    "configuration_schema_version": 2,
                    "table_updater_class_import_path": {
                        "module": "examples",
                        "qualname": "ObservationsUpdater",
                    },
                },
            }
            first = TimeIndexTableUpdate.get_or_create(**payload)
            second = TimeIndexTableUpdate.get_or_create(**payload)
            assert isinstance(first, TimeIndexTableUpdate)
            assert first.uid == second.uid
            assert first.output_table.uid == str(table_uid)
            assert first.data_source_uid == str(source_uid)
            assert first.table_updater_source_code == "updaters/observations.py"
            assert first.update_details is not None
            assert first.update_details.table_update_uid == str(first.uid)
            with Session(engine) as session:
                nodes = session.query(UpdateNode).all()
                assert len(nodes) == 1
                assert nodes[0].code_repository_branch_uid == branch_uid
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    organization_uid=organization_uid,
                    environment_uid=environment_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                session.commit()
            denied = client.post(
                "/time-index-table-updates/get-or-create/",
                json={**payload, "current_code_repository_branch_uid": str(branch_uid)},
            )
            assert denied.status_code == 404
            with Session(engine) as session:
                assert session.query(UpdateNode).count() == 1
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()
