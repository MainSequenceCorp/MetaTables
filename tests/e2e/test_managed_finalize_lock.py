"""Finalization inspects tables before the catalog lock and trusts only what still holds under it (#206).

Each change below is committed by another connection while the inspection runs. SQLite
allows one writer, so the commit itself proves that the finalization holds no lock then.
"""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from metatables.api.app.main import app
from metatables.api.app.routes import managed_finalize
from metatables.api.backend.backends.operations import PhysicalConnectionUnavailable
from metatables.api.backend.backends.registry import engine_descriptor
from metatables.api.backend.domain.catalog_rules import TableRegistration
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import DataSource, MetaTable, Namespace
from tests.e2e.test_managed_finalize_unchanged import finalized as finalized

PARENTS, CHILDREN = 0, 1


@pytest.fixture
def during(finalized):
    """Runs ``change(attempt)`` after each inspection has read the tables, before it answers."""
    key = managed_finalize.physical_finalization_introspector
    introspect, calls = app.dependency_overrides[key](), []

    def install(change):
        def inspect(**command):
            calls.append(command)
            answer = introspect(**command)
            change(len(calls))
            return answer

        app.dependency_overrides[key] = lambda: inspect
        return calls

    return install


@pytest.fixture
def locks(monkeypatch):
    """The times the exclusive catalog lock was taken."""
    catalog, taken = engine_descriptor("sqlite").catalog, []
    take = catalog.lock
    monkeypatch.setattr(catalog, "lock", lambda session: (taken.append("lock"), take(session))[1])
    return taken


def commit(finalized, change):
    with Session(finalized.engine) as other:
        change(other)
        other.commit()


def stored(finalized, position):
    with Session(finalized.engine) as session:
        return session.get(MetaTable, finalized.uids[position])


def add_column(finalized, name, column):
    finalized.snapshots[name]["columns"].append({
        "name": column, "data_type": "integer", "backend_type": "integer", "nullable": True,
        "ordinal_position": len(finalized.snapshots[name]["columns"]) + 1})


def columns(table):
    return [column["name"] for column in table.introspection_snapshot["columns"]]


def error_codes(response):
    return [(row["error"] or {}).get("code") for row in response.json()["tables"]]


def test_the_lock_is_taken_after_the_inspection_and_before_the_writes(finalized, during, locks):
    add_column(finalized, "children", "added")
    order = locks  # one list, in the order things happen

    def unrelated(attempt):
        order.append("inspected")
        commit(finalized, lambda other: other.add(Namespace(uid=uuid4(), data_source_uid=uuid4(), name="unrelated")))
        event.listen(finalized.engine, "before_cursor_execute", record)

    def record(_connection, _cursor, sql, *_):
        if sql.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            order.append("write")

    during(unrelated)
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert order[:3] == ["inspected", "lock", "write"] and order.count("inspected") == 1
    assert columns(stored(finalized, CHILDREN))[-1] == "added"


def test_an_unchanged_table_is_inspected_once_outside_the_lock(finalized, during, locks):
    calls = during(lambda attempt: commit(
        finalized, lambda other: other.add(Namespace(uid=uuid4(), data_source_uid=uuid4(), name="unrelated"))))
    response = finalized.finalize()
    assert response.status_code == 200 and response.json()["finalized_count"] == 0
    assert len(calls) == len(locks) == 1


@pytest.mark.parametrize("change", ["access", "deleted"])
def test_a_table_lost_during_the_inspection_is_not_finalized(finalized, during, change):
    """The checks under the lock decide; the rest of the batch still finalizes."""
    add_column(finalized, "children", "added")
    add_column(finalized, "parents", "added")
    uid = finalized.uids[CHILDREN]

    def lose(attempt):
        commit(finalized, lambda other: GrantRepository(other).revoke_table_grant(
            table_uid=uid, principal_kind="user", principal_uid=finalized.user)
            if change == "access" else other.delete(other.get(MetaTable, uid)))

    calls = during(lose)
    response = finalized.finalize()
    assert response.status_code == 409 and error_codes(response) == [None, "meta_table_not_found"]
    table = stored(finalized, CHILDREN)
    assert table is None if change == "deleted" else "added" not in columns(table)
    assert "added" in columns(stored(finalized, PARENTS)) and len(calls) == 1


def test_a_version_table_lost_during_the_inspection_refuses_the_batch(finalized, during):
    with Session(finalized.engine) as session:
        root = CatalogRepository(session).register_table(TableRegistration(
            data_source_uid=session.get(MetaTable, finalized.uids[0]).data_source_uid,
            physical_table_name="alembic_version", management_mode="platform_managed",
            schema_management_mode="alembic_managed", provisioning_status="active",
            migration_provider_key="example:data", migration_package="example", migration_namespace="data"))
        GrantRepository(session).set_table_grant(
            table_uid=root.uid, principal_kind="user", principal_uid=finalized.user, role="owner")
        session.commit()
        root_uid = root.uid
    finalized.payload["alembic_version_meta_table_uid"] = str(root_uid)
    add_column(finalized, "children", "added")
    during(lambda attempt: commit(finalized, lambda other: GrantRepository(other).revoke_table_grant(
        table_uid=root_uid, principal_kind="user", principal_uid=finalized.user)))
    assert finalized.finalize().status_code == 404
    assert "added" not in columns(stored(finalized, CHILDREN))


def test_a_binding_moved_during_the_inspection_is_inspected_again(finalized, during):
    finalized.snapshots["moved"] = {**deepcopy(finalized.snapshots["children"]), "table_name": "moved"}
    add_column(finalized, "moved", "only_in_moved")

    def move(attempt):
        if attempt == 1:
            commit(finalized, lambda other: setattr(
                other.get(MetaTable, finalized.uids[CHILDREN]), "physical_table_name", "moved"))

    calls = during(move)
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert [[name for _, name in call["physical_tables"]] for call in calls] == [
        ["parents", "children"], ["parents", "moved"]]
    table = stored(finalized, CHILDREN)
    assert table.physical_table_name == "moved" and columns(table)[-1] == "only_in_moved"


def test_tables_moved_to_another_data_source_are_inspected_there(finalized, during):
    before, after = stored(finalized, PARENTS).data_source_uid, uuid4()
    resolved = []

    def resolve(uid):
        resolved.append(uid)
        return SimpleNamespace(class_type="postgresql")

    def move(attempt):
        if attempt == 1:
            commit(finalized, lambda other: [
                setattr(other.get(MetaTable, uid), "data_source_uid", after) for uid in finalized.uids])

    app.dependency_overrides[managed_finalize.data_source_provider] = lambda: SimpleNamespace(get=resolve)
    during(move)
    assert finalized.finalize().status_code == 200
    assert resolved == [before, after]


def test_changed_data_source_settings_are_resolved_and_inspected_again(finalized, during):
    """Resolving a DataSource may wait for its Secrets, so a retry does not hold the lock for it."""
    source_uid = stored(finalized, PARENTS).data_source_uid
    commit(finalized, lambda session: session.add(DataSource(
        uid=source_uid, created_by_user_uid=finalized.user, display_name="Source", class_type="postgresql",
        configuration={"host": "before"})))

    def repoint(attempt):
        if attempt == 1:
            commit(finalized, lambda other: setattr(
                other.get(DataSource, source_uid), "configuration", {"host": "after"}))

    resolved = []

    def resolve(uid):
        resolved.append(uid)
        commit(finalized, lambda other: other.add(Namespace(uid=uuid4(), data_source_uid=uuid4(), name=f"unrelated-{len(resolved)}")))
        return SimpleNamespace(class_type="postgresql")

    app.dependency_overrides[managed_finalize.data_source_provider] = lambda: SimpleNamespace(get=resolve)
    calls = during(repoint)
    assert finalized.finalize().status_code == 200
    assert len(calls) == 2 and resolved == [source_uid] * 2


def test_an_older_inspection_never_overwrites_a_newer_finalization(finalized, during):
    """Another upgrade adds a column and finalizes while this request's inspection is on its way back."""
    def newer(attempt):
        if attempt == 1:
            add_column(finalized, "children", "newer")
            assert finalized.finalize().status_code == 200

    calls = during(newer)
    response = finalized.finalize()
    assert response.status_code == 200, response.text
    assert columns(stored(finalized, CHILDREN))[-1] == "newer"
    assert len(calls) == 3  # this request, the newer one, and this one again


def test_a_table_that_keeps_changing_fails_alone_after_bounded_attempts(finalized, during, locks):
    add_column(finalized, "children", "added")
    add_column(finalized, "parents", "added")
    calls = during(lambda attempt: commit(finalized, lambda other: setattr(
        other.get(MetaTable, finalized.uids[CHILDREN]), "alembic_revision", f"other-{attempt}")))
    response = finalized.finalize()
    assert response.status_code == 409
    assert error_codes(response) == [None, "table_changed_during_inspection"]
    assert len(calls) == len(locks) == managed_finalize.INSPECTION_ATTEMPTS
    table = stored(finalized, CHILDREN)
    assert "added" not in columns(table) and table.alembic_revision == f"other-{len(calls)}"
    assert "added" in columns(stored(finalized, PARENTS))


def test_a_failed_inspection_or_a_refused_batch_never_takes_the_lock(finalized, during, locks):
    def unavailable(attempt):
        raise PhysicalConnectionUnavailable()

    during(unavailable)
    assert finalized.finalize().status_code == 503
    with Session(finalized.engine) as session:
        for uid in finalized.uids:
            GrantRepository(session).revoke_table_grant(
                table_uid=uid, principal_kind="user", principal_uid=finalized.user)
        session.commit()
    locks.clear()
    response = finalized.finalize()
    assert response.status_code == 409 and error_codes(response) == ["meta_table_not_found"] * 2
    assert locks == []
    with Session(finalized.engine) as session:
        assert set(session.scalars(select(MetaTable.provisioning_status))) == {"active"}
