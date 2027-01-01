"""Unchanged finalization does no metadata DML; fresh checks and repair still run."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes import managed_finalize
from metatables.api.backend.backends.contracts import PhysicalIntrospectionError
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import (
    Base,
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
)


@pytest.fixture
def finalized(tmp_path):
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user, source = uuid4(), uuid4()
    uids = []
    snapshots = {}
    for name in ("parents", "children"):
        snapshots[name] = {
            "schema_name": "public", "table_name": name, "owner_reachable": True,
            "columns": [
                {"name": "id", "data_type": "integer", "backend_type": "integer",
                 "nullable": False, "ordinal_position": 1},
                {"name": "value", "data_type": "integer", "backend_type": "integer",
                 "nullable": True, "ordinal_position": 2},
            ],
            "indexes": [
                {"name": "by_value", "columns": ["value"], "unique": False},
                {"name": "by_id", "columns": ["id"], "unique": True},
            ],
            "constraints": [{"constraint_type": "p", "source_columns": ["id"]}],
        }
    snapshots["children"]["constraints"].append({
        "constraint_type": "f", "name": "parent_fk", "source_columns": ["value"],
        "target_schema_name": "public", "target_table_name": "parents",
        "target_columns": ["id"], "on_delete": "restrict",
    })
    with Session(engine) as session:
        for name in snapshots:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source, physical_table_name=name,
                management_mode="platform_managed", schema_management_mode="alembic_managed",
                provisioning_status="reserved", migration_provider_key="example:data",
                migration_package="example", migration_namespace="data",
                table_contract={"physical": {}, "columns": [{"name": "id", "data_type": "integer"}],
                                "indexes": [], "foreign_keys": []},
            ))
            uids.append(table.uid)
            GrantRepository(session).set_table_grant(
                table_uid=table.uid, principal_kind="user", principal_uid=user, role="owner",
            )
        session.commit()

    inspections, statements = [], []

    def introspect(*, source, physical_tables):
        inspections.append(physical_tables)
        return {(schema, name): deepcopy(snapshots[name]) for schema, name in physical_tables}

    def session_override():
        with Session(engine) as session:
            yield session

    def record(_connection, _cursor, sql, _parameters, _context, _executemany):
        if sql.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    app.dependency_overrides[catalog_session] = session_override
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user)
    app.dependency_overrides[managed_finalize.data_source_provider] = lambda: SimpleNamespace(
        get=lambda uid: SimpleNamespace(class_type="postgresql"))
    app.dependency_overrides[managed_finalize.physical_finalization_introspector] = lambda: introspect
    try:
        with TestClient(app) as client:
            payload = {"meta_table_uids": list(map(str, uids)), "migration_provider_key": "example:data",
                       "alembic_revision": "0001"}

            def finalize():
                statements.clear()
                return client.post("/meta-tables/finalize-managed/", json=payload)

            response = finalize()
            assert response.status_code == 200, response.text
            yield SimpleNamespace(engine=engine, user=user, uids=uids, snapshots=snapshots,
                                  inspections=inspections, statements=statements, payload=payload,
                                  finalize=finalize)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def projection_uids(engine):
    with Session(engine) as session:
        return {model: set(session.scalars(select(model.uid)))
                for model in (MetaTableColumn, MetaTableIndex, MetaTableForeignKey)}


def test_unchanged_finalization_has_no_catalog_writes_and_keeps_projection_uids(finalized):
    before = projection_uids(finalized.engine)
    # Reflection may return independent objects in a different order.
    for snapshot in finalized.snapshots.values():
        snapshot["indexes"].reverse()
        snapshot["constraints"].reverse()
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert response.json()["finalized_count"] == 0
    assert len(finalized.inspections) == 2
    assert finalized.statements == []
    assert projection_uids(finalized.engine) == before


def test_finalization_logs_its_catalog_lock_wait_and_hold(finalized, monkeypatch):
    """The hold leaves out the physical inspection, which runs before the lock (MetaTables #206, #207)."""
    from metatables.api import request_timing
    from metatables.api.backend.backends.registry import engine_descriptor

    now, logged, write = [0.0], {}, request_timing.log_fields
    monkeypatch.setattr(request_timing, "_clock", lambda: now[0])

    def log_fields(scope):
        logged[scope["path"]] = fields = write(scope)
        return fields

    monkeypatch.setattr(request_timing, "log_fields", log_fields)
    # SQLite takes its lock as a transaction begins and reports none: a hosted engine stands in.
    catalog = engine_descriptor("sqlite").catalog
    take = catalog.lock

    def lock(session):
        with request_timing.catalog_lock_wait(exclusive=session):
            take(session)
            now[0] += 3

    monkeypatch.setattr(catalog, "lock", lock)
    introspect = app.dependency_overrides[managed_finalize.physical_finalization_introspector]()
    compare = managed_finalize.contract_projection_matches

    def slow(**command):
        now[0] += 5
        return introspect(**command)

    def reconcile(*args):
        now[0] += 1
        return compare(*args)

    app.dependency_overrides[managed_finalize.physical_finalization_introspector] = lambda: slow
    monkeypatch.setattr(managed_finalize, "contract_projection_matches", reconcile)
    assert finalized.finalize().status_code == 200
    fields = logged["/meta-tables/finalize-managed/"]
    # One second for each of the two tables it reconciles under the lock.
    assert fields["catalog_lock_wait_ms"] == 3000 and fields["catalog_lock_hold_ms"] == 2000


@pytest.mark.parametrize("damage", ["column_scalar", "column_fragment", "missing_column",
                                    "index_scalar", "index_fragment", "missing_index",
                                    "fk_scalar", "fk_fragment", "missing_fk", "extra_column"])
def test_equal_contract_with_damaged_projection_is_repaired(finalized, damage):
    uid = finalized.uids[1]
    with Session(finalized.engine) as session:
        column = session.scalar(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == uid, MetaTableColumn.name == "value"))
        index = session.scalar(select(MetaTableIndex).where(
            MetaTableIndex.meta_table_uid == uid, MetaTableIndex.name == "by_value"))
        fk = session.scalar(select(MetaTableForeignKey).where(MetaTableForeignKey.source_table_uid == uid))
        original = deepcopy(session.get(MetaTable, uid).table_contract)
        if damage.endswith("fragment"):
            row = {"column_fragment": column, "index_fragment": index, "fk_fragment": fk}[damage]
            row.contract_fragment = {**row.contract_fragment, "name": "damaged"}
        elif damage.startswith("missing"):
            session.delete({"missing_column": column, "missing_index": index, "missing_fk": fk}[damage])
        elif damage == "column_scalar":
            column.nullable = False
        elif damage == "index_scalar":
            index.unique = True
        elif damage == "fk_scalar":
            fk.on_delete = "cascade"
        else:
            session.add(MetaTableColumn(meta_table_uid=uid, name="extra", data_type="integer"))
        session.commit()
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert finalized.statements
    with Session(finalized.engine) as session:
        assert session.get(MetaTable, uid).table_contract == original
    # Repair converges to a state requiring no more writes.
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []


def test_revision_only_update_preserves_projections(finalized):
    before = projection_uids(finalized.engine)
    finalized.payload["alembic_revision"] = "0002"
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert finalized.statements and all(sql.lstrip().upper().startswith("UPDATE META_TABLE ")
                                        for sql in finalized.statements)
    assert projection_uids(finalized.engine) == before


def test_self_reference_repairs_missing_key_projection(finalized):
    finalized.snapshots["children"]["constraints"][1]["target_table_name"] = "children"
    assert finalized.finalize().status_code == 200
    with Session(finalized.engine) as session:
        column = session.scalar(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == finalized.uids[1], MetaTableColumn.name == "id"))
        session.delete(column)
        session.commit()
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []


def test_semantic_metadata_change_refreshes_projection_at_same_revision(finalized):
    uid = finalized.uids[1]
    with Session(finalized.engine) as session:
        table = session.get(MetaTable, uid)
        contract = deepcopy(table.table_contract)
        contract["columns"][1]["description"] = "Updated meaning"
        table.table_contract = contract
        session.commit()
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    with Session(finalized.engine) as session:
        column = session.scalar(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == uid, MetaTableColumn.name == "value"))
        assert column.description == "Updated meaning"
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []


def test_drift_and_failed_finalization_are_repaired_at_same_revision(finalized, monkeypatch):
    finalized.snapshots["children"]["columns"].append({
        "name": "new_column", "data_type": "integer", "backend_type": "integer",
        "nullable": True, "ordinal_position": 3,
    })
    original = managed_finalize.materialize_contract_projection
    with monkeypatch.context() as failure:
        def fail(*args, **kwargs):
            raise IntegrityError("injected projection failure", {}, Exception("failure"))
        failure.setattr(managed_finalize, "materialize_contract_projection", fail)
        response = finalized.finalize()
        assert response.status_code == 409, response.text
        assert response.json()["failed_count"] == 1
    with Session(finalized.engine) as session:
        assert "new_column" not in {row.name for row in session.scalars(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == finalized.uids[1]))}
    assert managed_finalize.materialize_contract_projection is original
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    with Session(finalized.engine) as session:
        assert "new_column" in {row.name for row in session.scalars(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == finalized.uids[1]))}
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []


@pytest.mark.parametrize("failure", ["missing", "inaccessible", "owner", "permission"])
def test_unchanged_state_still_runs_fresh_checks(finalized, failure):
    if failure == "permission":
        with Session(finalized.engine) as session:
            GrantRepository(session).revoke_table_grant(
                table_uid=finalized.uids[1], principal_kind="user", principal_uid=finalized.user)
            session.commit()
    elif failure == "owner":
        finalized.snapshots["children"]["owner_reachable"] = False
    else:
        finalized.snapshots["children"] = PhysicalIntrospectionError(
            "physical_table_not_found" if failure == "missing" else "physical_table_inaccessible")
    response = finalized.finalize()
    assert response.status_code == 409, response.text
    assert response.json()["failed_count"] == 1
    assert finalized.statements == []
    if failure == "permission":
        assert [name for _, name in finalized.inspections[-1]] == ["parents"]


def test_authored_metadata_changes_only_semantics_and_converges(finalized):
    uid = finalized.uids[1]
    finalized.payload["authored_metadata"] = {str(uid): {
        "description": "Changed authored table meaning",
        "labels": ["authored"],
        "columns": [{"name": "value", "description": "Changed authored column meaning",
                     "label": "Value", "logical_name": "semantic_value"}],
    }}
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    with Session(finalized.engine) as session:
        table = session.get(MetaTable, uid)
        assert table.description == "Changed authored table meaning"
        column = session.scalar(select(MetaTableColumn).where(
            MetaTableColumn.meta_table_uid == uid, MetaTableColumn.name == "value"))
        assert column.description == "Changed authored column meaning"
        assert column.data_type == "integer" and column.nullable
    before = projection_uids(finalized.engine)
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []
    assert projection_uids(finalized.engine) == before


@pytest.mark.parametrize("invalid", ["shape", "unrequested", "denied"])
def test_authored_metadata_cannot_bypass_shape_or_writer_admission(finalized, invalid):
    uid = finalized.uids[1]
    metadata = {"description": "Must not be applied"}
    if invalid == "shape":
        metadata["columns"] = [{"name": "value", "data_type": "text", "nullable": False}]
    if invalid == "unrequested":
        uid = uuid4()
    if invalid == "denied":
        with Session(finalized.engine) as session:
            GrantRepository(session).revoke_table_grant(
                table_uid=uid, principal_kind="user", principal_uid=finalized.user)
            session.commit()
    finalized.payload["authored_metadata"] = {str(uid): metadata}
    response = finalized.finalize()
    assert response.status_code == (409 if invalid == "denied" else 422)
    assert finalized.statements == []
    with Session(finalized.engine) as session:
        assert session.get(MetaTable, finalized.uids[1]).description != "Must not be applied"


def test_failed_authored_metadata_finalization_rolls_back_and_retries(finalized, monkeypatch):
    uid = finalized.uids[1]
    finalized.payload["authored_metadata"] = {str(uid): {
        "description": "Retry table description", "labels": ["retry"],
        "columns": [{"name": "value", "description": "Retry column description"}],
    }}
    with Session(finalized.engine) as session:
        before = session.get(MetaTable, uid).description
    with monkeypatch.context() as failure:
        failure.setattr(managed_finalize, "materialize_contract_projection",
                       lambda *a, **kw: (_ for _ in ()).throw(IntegrityError("insert", {}, Exception())))
        assert finalized.finalize().status_code == 409
    with Session(finalized.engine) as session:
        assert session.get(MetaTable, uid).description == before
    assert finalized.finalize().status_code == 200
    with Session(finalized.engine) as session:
        assert session.get(MetaTable, uid).description == "Retry table description"
    assert finalized.finalize().status_code == 200
    assert finalized.statements == []


def _unchanged_finalize_statements(tmp_path, count):
    """Catalog statements of an unchanged finalization of ``count`` tables, each but the
    first holding a foreign key to the first."""
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{tmp_path / f'catalog-{count}.sqlite'}")
    Base.metadata.create_all(engine)
    user, source, uids, snapshots = uuid4(), uuid4(), [], {}
    for position in range(count):
        name = f"t{position}"
        snapshots[name] = {
            "schema_name": "public", "table_name": name, "owner_reachable": True,
            "columns": [{"name": "id", "data_type": "integer", "backend_type": "integer",
                         "nullable": False, "ordinal_position": 1},
                        {"name": "parent", "data_type": "integer", "backend_type": "integer",
                         "nullable": True, "ordinal_position": 2}],
            "indexes": [], "constraints": [{"constraint_type": "p", "source_columns": ["id"]}],
        }
        if position:
            snapshots[name]["constraints"].append({
                "constraint_type": "f", "name": f"{name}_parent", "source_columns": ["parent"],
                "target_schema_name": "public", "target_table_name": "t0", "target_columns": ["id"]})
    with Session(engine) as session:
        for name in snapshots:
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source, physical_table_name=name,
                management_mode="platform_managed", schema_management_mode="alembic_managed",
                provisioning_status="reserved", migration_provider_key="example:data",
                migration_package="example", migration_namespace="data",
                table_contract={"physical": {}, "columns": [{"name": "id", "data_type": "integer"}],
                                "indexes": [], "foreign_keys": []},
            ))
            uids.append(str(table.uid))
            GrantRepository(session).set_table_grant(table_uid=table.uid, principal_kind="user",
                                                     principal_uid=user, role="owner")
        session.commit()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

    def session_override():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[catalog_session] = session_override
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user)
    app.dependency_overrides[managed_finalize.data_source_provider] = lambda: SimpleNamespace(
        get=lambda uid: SimpleNamespace(class_type="postgresql"))
    app.dependency_overrides[managed_finalize.physical_finalization_introspector] = lambda: (
        lambda *, source, physical_tables: {(schema, name): deepcopy(snapshots[name])
                                            for schema, name in physical_tables})
    try:
        with TestClient(app) as client:
            payload = {"meta_table_uids": uids, "migration_provider_key": "example:data"}
            assert client.post("/meta-tables/finalize-managed/", json=payload).status_code == 200
            statements.clear()
            response = client.post("/meta-tables/finalize-managed/", json=payload)
            assert response.status_code == 200, response.text
            assert response.json()["finalized_count"] == 0
            return len(statements)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_unchanged_finalization_reads_the_catalog_per_batch_not_per_table(tmp_path):
    """Each statement is a round trip to a remote catalog (MetaTables #63)."""
    assert _unchanged_finalize_statements(tmp_path, 2) == _unchanged_finalize_statements(tmp_path, 12)


def test_finalization_applies_the_namespaces_the_code_declares(finalized):
    """The table's provider adds and removes declared namespaces; nothing else does (ADR 0028)."""
    from metatables.api.backend.persistence.memberships import namespaces_by_table
    from metatables.api.backend.persistence.models import Namespace

    parents, children = finalized.uids

    def memberships(uid):
        with Session(finalized.engine) as session:
            return [(item["name"], item["source"]) for item in namespaces_by_table(session, [uid])[uid]]

    def finalize(namespaces, **changes):
        payload = {**finalized.payload, "authored_metadata": {str(parents): {"namespaces": namespaces}}, **changes}
        with TestClient(app) as client:
            return client.post("/meta-tables/finalize-managed/", json=payload)

    assert finalize(["Ledger", "ledger-shared"]).status_code == 200
    assert memberships(parents) == [("ledger", "declared"), ("ledger-shared", "declared")]
    assert memberships(children) == []  # Only the table the request names.
    with Session(finalized.engine) as session:
        assert sorted(session.scalars(select(Namespace.name))) == ["ledger", "ledger-shared"]

    # The code drops a namespace: the next finalization removes the membership.
    assert finalize(["ledger"]).status_code == 200
    assert memberships(parents) == [("ledger", "declared")]

    # A finalization that names no provider changes no namespace.
    unnamed = finalize(["ledger", "elsewhere"], migration_provider_key=None)
    assert unnamed.status_code == 409
    row = next(row for row in unnamed.json()["tables"] if row["meta_table_uid"] == str(parents))
    assert row["error"]["code"] == "provider_required"
    assert memberships(parents) == [("ledger", "declared")]

    # A namespace the caller may not create tables in is refused, naming it; nothing changes.
    with Session(finalized.engine) as session:
        CatalogRepository(session).get_or_create_namespace(name="taken")
        session.commit()
    refused = finalize(["ledger", "taken"])
    assert refused.status_code == 409
    row = next(row for row in refused.json()["tables"] if row["meta_table_uid"] == str(parents))
    assert row["error"]["code"] == "namespace_access_required" and row["error"]["namespace"] == "taken"
    assert memberships(parents) == [("ledger", "declared")]


def test_people_add_and_remove_a_table_from_namespaces(finalized):
    from metatables.api.backend.persistence.models import GrantAudit

    parents = finalized.uids[0]
    with Session(finalized.engine) as session:
        for name in ("shared", "closed"):
            namespace, _ = CatalogRepository(session).get_or_create_namespace(name=name)
            if name == "shared":
                GrantRepository(session).set_namespace_grant(
                    namespace_uid=namespace.uid, principal_kind="user", principal_uid=finalized.user, role="editor")
        session.commit()
    with TestClient(app) as client:
        url = f"/meta-tables/{parents}/namespaces/changes/"
        added = client.post(url, json={"add": ["Shared"]})
        assert added.status_code == 200, added.text
        assert added.json()["namespace_changes"] == {"added": ["shared"], "removed": []}
        assert [(n["name"], n["source"]) for n in added.json()["namespaces"]] == [("shared", "manual")]

        refused = client.post(url, json={"add": ["closed"]})
        assert refused.status_code == 403 and refused.json()["detail"]["namespace"] == "closed"
        assert client.post(url, json={"add": ["nowhere"]}).status_code == 422
        assert client.patch(f"/meta-tables/{parents}/", json={"namespace": "shared"}).status_code == 422

        removed = client.post(url, json={"remove": ["shared"]})
        assert removed.status_code == 200 and removed.json()["namespaces"] == []
        history = client.get(f"/meta-tables/{parents}/access-history/").json()
        assert [(row["reason"], row["principal_kind"]) for row in history if row["principal_kind"] == "ns"] == [
            ("namespace_removed", "ns"), ("namespace_added", "ns")]
    with Session(finalized.engine) as session:
        assert session.query(GrantAudit).filter(GrantAudit.principal_kind == "ns").count() == 2
