"""The public metadata patch stays inside the local table grant boundary."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables import MetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base
from metatables.api.backend.persistence.models import MetaTable as StoredTable


def test_public_patch_updates_metadata_and_honors_grant_revocation(tmp_path, monkeypatch, stub_source_metadata):
    from metatables.models import base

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
            role="owner",
        )
        session.commit()

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid
    )
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                MetaTable,
                "_sdk_owned_query_context",
                classmethod(lambda cls, operation: {}),
            )
            monkeypatch.setattr(
                base,
                "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type,
                    urlsplit(url).path,
                    json=(payload or {}).get("json"),
                    params=(payload or {}).get("params"),
                ),
            )
            public = MetaTable(
                uid=str(table_uid),
                management_mode="external_registered",
                physical_table_name="observations",
            )
            with Session(engine) as session:
                namespace, _ = CatalogRepository(session).get_or_create_namespace(name="Research")
                GrantRepository(session).set_namespace_grant(namespace_uid=namespace.uid, principal_kind="user", principal_uid=user_uid, role="editor")
                namespace_uid = namespace.uid
                session.commit()
            changed = public.patch(
                identifier="observations_v2",
                description="Fresh catalog description",
                labels=["reviewed"],
                protect_from_deletion=True,
            )
            assert changed.identifier == "observations_v2"
            # A table joins a namespace through its own request, never through PATCH (ADR 0028).
            assert changed.namespace_names == []
            added = changed.add_to_namespace("Research")
            assert added["namespace_changes"] == {"added": ["research"], "removed": []}
            assert changed.namespace_names == ["research"]
            assert [n["source"] for n in added["namespaces"]] == ["manual"]
            # The table has a direct owner, so it may leave its last namespace.
            assert changed.remove_from_namespace("research")["namespace_changes"]["removed"] == ["research"]
            assert changed.namespace_names == []
            changed.add_to_namespace("research")
            assert changed.labels == ["reviewed"]
            assert changed.protect_from_deletion is True
            assert changed.physical_table_name == "observations"
            contract = {
                "physical": {"table_name": "observations"},
                "columns": [
                    {"name": "uid", "data_type": "uuid", "primary_key": True},
                    {"name": "reading", "data_type": "float64"},
                ],
                "indexes": [{"name": "reading_idx", "columns": ["reading"]}],
                "foreign_keys": [],
            }
            contract_changed = changed.patch(table_contract=contract)
            assert [column.name for column in contract_changed.columns] == ["uid", "reading"]
            assert contract_changed.table_contract["version"] == "relational-table.v1"
            assert len(contract_changed.indexes_meta) == 1
            with Session(engine) as session:
                stored = session.get(StoredTable, table_uid)
                assert stored.description == "Fresh catalog description"
                assert stored.protect_from_deletion is True
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    principal_kind="user",
                    principal_uid=user_uid,
                )
                GrantRepository(session).revoke_namespace_grant(namespace_uid=namespace_uid, principal_kind="user", principal_uid=user_uid)
                session.commit()
            denied = client.patch(
                f"/meta-tables/{table_uid}/", json={"description": "must not change"}
            )
            assert denied.status_code == 404
            with Session(engine) as session:
                assert session.get(StoredTable, table_uid).description == "Fresh catalog description"
    finally:
        app.dependency_overrides.pop(catalog_session, None)
        app.dependency_overrides.pop(admit_request, None)
        engine.dispose()
