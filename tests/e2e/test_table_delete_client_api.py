"""Ordinary public deletion retains catalog state until physical DROP succeeds."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.app.routes.table_delete import data_source_provider, physical_table_deleter
from api.backend.domain.catalog_rules import TableRegistration
from api.backend.integrations.postgresql_table_delete import PhysicalTableDeleteError
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, PhysicalOperation
from api.backend.persistence.models import MetaTable as StoredTable
from metatables import MetaTable


def test_public_delete_requires_edit_and_journals_physical_drop(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        CatalogRepository(session).set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        table = CatalogRepository(session).register_table(TableRegistration(
            organization_uid=organization_uid, environment_uid=environment_uid,
            data_source_uid=source_uid, physical_table_name="observations",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
        ))
        table_uid = table.uid
        hidden = CatalogRepository(session).register_table(TableRegistration(
            organization_uid=organization_uid, environment_uid=environment_uid,
            data_source_uid=source_uid, physical_table_name="hidden",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
        ))
        hidden_uid = hidden.uid
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid, organization_uid=organization_uid,
            environment_uid=environment_uid, principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=True,
        )
        session.commit()

    class Sources:
        calls = 0

        def get(self, uid, *, organization_uid, environment_uid):
            assert (uid, organization_uid, environment_uid) == (
                source_uid, globals_org, globals_env
            )
            self.calls += 1
            return object()

    globals_org, globals_env = organization_uid, environment_uid
    sources = Sources()
    drops = []

    def physical_drop(**kwargs):
        drops.append(kwargs)

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_table_deleter] = lambda: physical_drop
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(MetaTable, "ROOT_URL", "https://metatables.test")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                MetaTable, "_sdk_owned_query_context",
                classmethod(lambda cls, operation: {"organization_environment_uid": str(environment_uid)}),
            )
            monkeypatch.setattr(
                models, "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, params=(payload or {}).get("params")
                ),
            )
            denied = client.delete(f"/meta-tables/{hidden_uid}/")
            assert denied.status_code == 404, denied.text
            assert sources.calls == 0
            assert MetaTable.destroy_by_uid(str(table_uid)) is None
            assert len(drops) == 1
            assert drops[0]["physical_table_name"] == "observations"
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid) is None
                assert session.get(StoredTable, hidden_uid) is not None
                operation = session.scalar(select(PhysicalOperation).where(
                    PhysicalOperation.idempotency_key == f"delete:{table_uid}"
                ))
                assert operation.status == "applied"
                assert operation.meta_table_uid is None
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_physical_drop_failure_preserves_catalog(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        CatalogRepository(session).set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        table = CatalogRepository(session).register_table(TableRegistration(
            organization_uid=organization_uid, environment_uid=environment_uid,
            data_source_uid=source_uid, physical_table_name="observations",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
        ))
        table_uid = table.uid
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid, organization_uid=organization_uid,
            environment_uid=environment_uid, principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=True,
        )
        session.commit()

    class Sources:
        def get(self, *_args, **_kwargs):
            return object()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_table_deleter] = lambda: (
        lambda **_kwargs: (_ for _ in ()).throw(PhysicalTableDeleteError("physical_table_delete_failed"))
    )
    try:
        with TestClient(app) as client:
            result = client.delete(f"/meta-tables/{table_uid}/")
            assert result.status_code == 409, result.text
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid) is not None
                operation = session.scalar(select(PhysicalOperation).where(
                    PhysicalOperation.idempotency_key == f"delete:{table_uid}"
                ))
                assert operation.status == "failed"
            app.dependency_overrides[physical_table_deleter] = lambda: (lambda **_kwargs: None)
            retried = client.delete(f"/meta-tables/{table_uid}/")
            assert retried.status_code == 204
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid) is None
                operation = session.scalar(select(PhysicalOperation).where(
                    PhysicalOperation.idempotency_key == f"delete:{table_uid}"
                ))
                assert operation.status == "applied"
                assert operation.attempt_count == 2
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_delete_reconciles_if_protection_changes_during_physical_drop(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    organization_uid, environment_uid, user_uid, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        CatalogRepository(session).set_environment_protection(
            organization_uid=organization_uid, environment_uid=environment_uid, protected=False
        )
        table = CatalogRepository(session).register_table(TableRegistration(
            organization_uid=organization_uid, environment_uid=environment_uid,
            data_source_uid=source_uid, physical_table_name="observations",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
        ))
        table_uid = table.uid
        ActorMembershipRepository(session).set_organization_member(
            organization_uid=organization_uid, user_uid=user_uid, active=True
        )
        GrantRepository(session).set_table_grant(
            table_uid=table_uid, organization_uid=organization_uid,
            environment_uid=environment_uid, principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=True,
        )
        session.commit()

    class Sources:
        def get(self, *_args, **_kwargs):
            return object()

    def physical_drop(**_kwargs):
        with Session(engine) as session:
            session.get(StoredTable, table_uid).protect_from_deletion = True
            session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid, environment_uid=environment_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_table_deleter] = lambda: physical_drop
    try:
        with TestClient(app) as client:
            result = client.delete(f"/meta-tables/{table_uid}/")
            assert result.status_code == 503
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid) is not None
                operation = session.scalar(select(PhysicalOperation).where(
                    PhysicalOperation.idempotency_key == f"delete:{table_uid}"
                ))
                assert operation.status == "reconciliation_required"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
