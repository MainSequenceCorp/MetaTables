"""The public managed finalization reconciles reserved catalog state from physical shape."""

from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from metatables import MetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes.managed_finalize import (
    data_source_provider,
    physical_finalization_introspector,
)
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, MetaTableColumn
from metatables.api.backend.persistence.models import MetaTable as StoredTable


def batch_introspector(single):
    from metatables.api.backend.backends.contracts import PhysicalIntrospectionError

    def batch(*, source, physical_tables):
        results = {}
        for schema, name in physical_tables:
            try:
                results[(schema, name)] = single(
                    source=source, physical_schema=schema, physical_table_name=name
                )
            except PhysicalIntrospectionError as exc:
                results[(schema, name)] = exc
        return results
    return batch


def test_finalization_batches_only_authorized_matching_bindings(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid, source_uid = uuid4(), uuid4()
    names = ["allowed", "denied", "wrong_provider", "wrong_source", "also_allowed"]
    uids = []
    with Session(engine) as session:
        for name in names:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=uuid4() if name == "wrong_source" else source_uid,
                physical_table_name=name, management_mode="platform_managed",
                schema_management_mode="alembic_managed", provisioning_status="reserved",
                migration_package="example", migration_namespace="data",
                migration_provider_key="other:data" if name == "wrong_provider" else "example:data",
                table_contract={"physical": {}, "columns": [{"name": "id", "data_type": "int64"}],
                                "indexes": [], "foreign_keys": []},
            ))
            uids.append(table.uid)
            if name != "denied":
                GrantRepository(session).set_table_grant(
                    table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                    can_view=True, can_edit=True,
                )
        session.commit()
    source_calls, batches = [], []

    class Sources:
        def get(self, uid):
            source_calls.append(uid)
            return object()

    def introspect(*, source, physical_tables):
        batches.append(physical_tables)
        return {(schema, name): {
            "schema_name": "public", "table_name": name,
            "columns": [{"name": "id", "data_type": "int64", "backend_type": "integer",
                         "ordinal_position": 1}], "indexes": [], "constraints": [],
        } for schema, name in physical_tables}

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user_uid)
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_finalization_introspector] = lambda: introspect
    try:
        with TestClient(app) as client:
            response = client.post("/meta-tables/finalize-managed/", json={
                "meta_table_uids": list(map(str, uids)), "migration_provider_key": "example:data",
            })
        assert response.status_code == 409, response.text
        assert source_calls == [source_uid]
        assert len(batches) == 1
        assert [name for _, name in batches[0]] == ["allowed", "also_allowed"]
        rows = response.json()["tables"]
        assert [row["meta_table_uid"] for row in rows] == list(map(str, uids))
        assert [row["error"]["code"] if row["error"] else None for row in rows] == [
            None, "meta_table_not_found", "provider_mismatch", "mixed_data_sources", None,
        ]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_public_finalize_managed_reconciles_and_activates_reserved_table(tmp_path, monkeypatch):
    from metatables import models

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    environment_uid, user_uid, source_uid = (uuid4() for _ in range(3))
    with Session(engine) as session:
        repo = CatalogRepository(session)
        pass
        table = repo.register_table(TableRegistration(
             data_source_uid=source_uid, physical_table_name="observations",
            management_mode="platform_managed", schema_management_mode="alembic_managed",
            provisioning_status="reserved", migration_package="example",
            migration_namespace="data", migration_provider_key="example:data",
            table_contract={
                "physical": {},
                "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
                "indexes": [], "foreign_keys": [],
            },
        ))
        table_uid = table.uid
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=True,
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

    def introspect(**kwargs):
        physical_calls.append(kwargs)
        return {
            "dialect": "postgresql", "schema_name": "public", "table_name": "observations",
            "columns": [
                {"name": "uid", "data_type": "uuid", "backend_type": "uuid",
                 "nullable": False, "ordinal_position": 1},
                {"name": "value", "data_type": "integer", "backend_type": "int4",
                 "nullable": True, "ordinal_position": 2},
            ],
            "indexes": [],
            "constraints": [{"name": "observations_pkey", "constraint_type": "p",
                             "source_columns": ["uid"]}],
        }

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: sources
    app.dependency_overrides[physical_finalization_introspector] = lambda: batch_introspector(introspect)
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
            monkeypatch.setattr(MetaTable, "build_session", classmethod(lambda cls: object()))
            monkeypatch.setattr(
                models, "_with_current_metatable_code_repository_context",
                lambda payload: payload,
            )
            monkeypatch.setattr(
                models, "make_request",
                lambda *, r_type, url, payload=None, **_kwargs: client.request(
                    r_type, urlsplit(url).path, json=(payload or {}).get("json")
                ),
            )
            result = MetaTable.finalize_managed({
                "meta_table_uids": [str(table_uid)],
                "migration_package": "example", "migration_namespace": "data",
                "migration_provider_key": "example:data", "alembic_revision": "abc123",
                "alembic_version_meta_table_uid": str(table_uid),
            })
            assert result.ok is True
            assert result.finalized_count == 1
            assert result.tables[0].physical_schema == "public"
            assert len(physical_calls) == 1
            with Session(engine) as session:
                stored = session.get(StoredTable, table_uid)
                assert stored.provisioning_status == "active"
                assert stored.protect_from_deletion is True
                assert stored.alembic_revision == "abc123"
                assert stored.alembic_version_meta_table_uid is None
                assert [name for name in session.scalars(select(MetaTableColumn.name).where(
                    MetaTableColumn.meta_table_uid == table_uid
                ))] == ["uid", "value"]
                GrantRepository(session).revoke_table_grant(
                    table_uid=table_uid,
                    principal_kind="user", principal_uid=user_uid,
                )
                session.commit()
            denied = client.post("/meta-tables/finalize-managed/", json={
                "meta_table_uids": [str(table_uid)],
            })
            assert denied.status_code == 409
            assert denied.json()["failed_count"] == 1
            assert sources.calls == 1
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_physical_finalization_resolves_fk_to_default_schema_catalog_binding(tmp_path):
    from metatables.api.backend.operations.finalize_managed import contract_from_physical_snapshot

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    environment_uid, source_uid = (uuid4() for _ in range(2))
    with Session(engine) as session:
        repository = CatalogRepository(session)
        target = repository.register_table(TableRegistration(
             data_source_uid=source_uid, physical_table_name="parents",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active",
            table_contract={
                "physical": {"table_name": "parents"},
                "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
                "indexes": [], "foreign_keys": [],
            },
        ))
        child = repository.register_table(TableRegistration(
             data_source_uid=source_uid, physical_table_name="children",
            management_mode="platform_managed", schema_management_mode="alembic_managed",
            provisioning_status="reserved", migration_package="example",
            migration_namespace="data", migration_provider_key="example:data",
            table_contract={
                "physical": {},
                "columns": [{"name": "parent_uid", "data_type": "uuid"}],
                "indexes": [], "foreign_keys": [],
            },
        ))
        contract = contract_from_physical_snapshot(session=session, table=child, snapshot={
            "schema_name": "public", "table_name": "children",
            "columns": [{"name": "parent_uid", "data_type": "uuid",
                         "backend_type": "uuid", "ordinal_position": 1}],
            "indexes": [],
            "constraints": [{"name": "children_parent_uid_fkey", "constraint_type": "f",
                             "source_columns": ["parent_uid"], "target_schema_name": "public",
                             "target_table_name": "parents", "target_columns": ["uid"],
                             "on_delete": "restrict"}],
        })
        assert contract["foreign_keys"][0]["target_meta_table_uid"] == str(target.uid)
    engine.dispose()


def test_finalize_managed_promotes_reserved_time_index_contract(tmp_path):
    from metatables.api.backend.persistence.models import TimeIndexTable

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    environment_uid, user_uid, source_uid = (uuid4() for _ in range(3))
    with Session(engine) as session:
        pass
        table = CatalogRepository(session).register_table(TableRegistration(
             data_source_uid=source_uid, physical_table_name="events",
            management_mode="platform_managed", schema_management_mode="alembic_managed",
            provisioning_status="reserved", migration_package="example",
            migration_namespace="events", migration_provider_key="example:events",
            table_contract={
                "table_kind": "time_indexed",
                "authoring": {"time_indexed": {"time_index_name": "observed_at"}},
                "physical": {},
                "columns": [{"name": "observed_at", "data_type": "datetime"}],
                "indexes": [], "foreign_keys": [],
            },
        ))
        table_uid = table.uid
        GrantRepository(session).set_table_grant(
            table_uid=table_uid,
            principal_kind="user", principal_uid=user_uid,
            can_view=True, can_edit=True,
        )
        session.commit()

    class Sources:
        def get(self, *_args, **_kwargs):
            return object()

    def introspect(**_kwargs):
        return {
            "schema_name": "public", "table_name": "events",
            "columns": [{"name": "observed_at", "data_type": "timestamp with time zone",
                         "backend_type": "timestamptz", "ordinal_position": 1,
                         "nullable": False}],
            "indexes": [], "constraints": [],
        }

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user_uid
    )
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_finalization_introspector] = lambda: batch_introspector(introspect)
    try:
        with TestClient(app) as client:
            result = client.post("/meta-tables/finalize-managed/", json={
                "meta_table_uids": [str(table_uid)],
                "migration_provider_key": "example:events",
            })
            assert result.status_code == 200, result.text
            assert result.json()["tables"][0]["table_kind"] == "time_indexed"
            with Session(engine) as session:
                table = session.get(StoredTable, table_uid)
                specialization = session.get(TimeIndexTable, table_uid)
                assert table.kind == "time_index"
                assert specialization.time_index_name == "observed_at"
                assert specialization.index_names == ["observed_at"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_finalize_managed_removes_only_named_tables_and_keeps_inaccessible_ones(tmp_path):
    """Absence is never removal; unreadable tables keep their contract (#50, #51)."""
    from metatables.api.backend.backends.contracts import PhysicalIntrospectionError

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user_uid, source_uid = uuid4(), uuid4()
    names = ["app__version", "missing_unnamed", "missing_named", "present_named",
             "inaccessible", "foreign_owner"]
    with Session(engine) as session:
        uids = {}
        for name in names:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source_uid, physical_table_name=name,
                management_mode="platform_managed", schema_management_mode="alembic_managed",
                provisioning_status="reserved", migration_package="example",
                migration_namespace="data", migration_provider_key="example:data",
                table_contract={
                    "physical": {},
                    "columns": [{"name": "uid", "data_type": "uuid", "primary_key": True}],
                    "indexes": [], "foreign_keys": [],
                },
            ))
            uids[name] = table.uid
            GrantRepository(session).set_table_grant(
                table_uid=table.uid, principal_kind="user", principal_uid=user_uid,
                can_view=True, can_edit=True,
            )
        session.commit()

    class Sources:
        def get(self, *_args, **_kwargs):
            return object()

    def introspect(*, physical_table_name, **_kwargs):
        if physical_table_name in {"app__version", "missing_named"}:
            raise PhysicalIntrospectionError("physical_table_not_found")
        if physical_table_name == "missing_unnamed":
            raise PhysicalIntrospectionError("physical_table_not_found", other_schemas=["metatables"])
        if physical_table_name == "inaccessible":
            raise PhysicalIntrospectionError("physical_table_inaccessible")
        return {
            "schema_name": "public", "table_name": physical_table_name,
            "columns": [{"name": "uid", "data_type": "uuid", "backend_type": "uuid",
                         "nullable": False, "ordinal_position": 1}],
            "indexes": [], "constraints": [],
            "owner_reachable": physical_table_name != "foreign_owner",
        }

    def override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = override_session
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user_uid)
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_finalization_introspector] = lambda: batch_introspector(introspect)
    try:
        with TestClient(app) as client:
            response = client.post("/meta-tables/finalize-managed/", json={
                "meta_table_uids": [str(uids[name]) for name in names],
                "migration_provider_key": "example:data",
                "alembic_version_meta_table_uid": str(uids["app__version"]),
                "removed_meta_table_uids": [
                    str(uids[name]) for name in ("app__version", "missing_named", "present_named")
                ],
            })
            assert response.status_code == 409, response.text
            rows = {row["physical_table_name"]: row for row in response.json()["tables"]}
            assert rows["app__version"]["error"]["code"] == "physical_table_missing"
            assert rows["missing_unnamed"]["error"] == {
                "code": "physical_table_missing",
                "detail": "Physical table is missing and the request did not name it as removed.",
                "other_schemas": ["metatables"],
            }
            assert rows["missing_named"]["deleted"] is True
            assert rows["present_named"]["provisioning_status"] == "active"
            assert rows["inaccessible"]["error"]["code"] == "physical_table_inaccessible"
            assert rows["foreign_owner"]["error"]["code"] == "physical_table_inaccessible"
            assert response.json()["deleted_count"] == 1
            with Session(engine) as session:
                stored = {name: session.get(StoredTable, uid) for name, uid in uids.items()}
                assert stored["missing_named"] is None
                for name in ("app__version", "missing_unnamed", "inaccessible", "foreign_owner"):
                    assert stored[name].provisioning_status == "reserved"
                    assert stored[name].table_contract["columns"][0]["name"] == "uid"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
