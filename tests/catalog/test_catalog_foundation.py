"""Catalog constraints and state rules without Django or a physical DataSource."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import (
    CatalogInvariantError,
    TableRegistration,
    TimeIndexSpec,
)
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.models import (
    Base,
    MetaTable,
    TimeIndexTable,
    UpdateDependency,
    UpdateDetails,
    UpdateTableDependency,
)
from api.backend.persistence.updates import UpdateRepository


@pytest.fixture
def session():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    with Session(engine) as current:
        yield current
    engine.dispose()


def registration(*, organization_uid, environment_uid, data_source_uid, **changes):
    values = {
        "organization_uid": organization_uid,
        "environment_uid": environment_uid,
        "data_source_uid": data_source_uid,
        "physical_table_name": "prices",
        "management_mode": "external_registered",
        "schema_management_mode": "external_registered",
        "provisioning_status": "active",
    }
    values.update(changes)
    return TableRegistration(**values)


def test_namespace_identity_and_cross_environment_assignment(session):
    organization_uid, environment_uid, other_environment_uid, source_uid = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    repo = CatalogRepository(session)
    namespace, created = repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="  Prices.Equities  ",
    )
    repeated, created_again = repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="prices.equities",
    )
    assert created and not created_again
    assert repeated.uid == namespace.uid
    assert namespace.name == "prices.equities"

    other_namespace, _ = repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=other_environment_uid,
        name="prices.equities",
    )
    table = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            namespace_uid=namespace.uid,
        )
    )
    with pytest.raises(CatalogInvariantError, match="table Environment"):
        repo.assign_namespace(table_uid=table.uid, namespace_uid=other_namespace.uid)
    assert table.namespace_uid == namespace.uid


def test_physical_identity_is_unique_even_when_schema_is_default(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    first = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            physical_schema=None,
        )
    )
    assert first.physical_schema == ""
    session.commit()
    with pytest.raises(IntegrityError):
        repo.register_table(
            registration(
                organization_uid=organization_uid,
                environment_uid=uuid4(),
                data_source_uid=source_uid,
                physical_schema="",
            )
        )
    session.rollback()
    assert session.scalar(select(MetaTable).where(MetaTable.uid == first.uid)) is not None


def test_database_rejects_reserved_external_table_even_when_repository_is_bypassed(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    table = CatalogRepository(session).register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
        )
    )
    session.commit()
    with pytest.raises(IntegrityError):
        session.execute(
            update(MetaTable)
            .where(MetaTable.uid == table.uid)
            .values(provisioning_status="reserved")
        )


def test_environment_gate_marks_existing_tables_but_disabling_does_not_unmark(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    first = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
        )
    )
    assert not first.protect_from_deletion
    repo.set_environment_protection(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        protected=True,
    )
    session.refresh(first)
    assert first.protect_from_deletion
    repo.set_environment_protection(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        protected=False,
    )
    session.refresh(first)
    assert first.protect_from_deletion
    second = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            physical_table_name="new_prices",
        )
    )
    assert not second.protect_from_deletion


def test_alembic_reservation_requires_migration_identity_and_stays_protected(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    base = dict(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        data_source_uid=source_uid,
        management_mode="platform_managed",
        schema_management_mode="alembic_managed",
        provisioning_status="reserved",
    )
    with pytest.raises(CatalogInvariantError, match="migration identity"):
        repo.register_table(TableRegistration(physical_table_name="prices", **base))

    table = repo.register_table(
        TableRegistration(
            physical_table_name="prices",
            migration_package="example",
            migration_namespace="default",
            **base,
        )
    )
    assert table.provisioning_status == "reserved"
    assert table.protect_from_deletion
    assert table.migration_provider_key == "example:default"


def test_time_index_registration_persists_validated_layout(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    table = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            time_index=TimeIndexSpec(
                time_index_name="observation_time",
                index_names=("observation_time", "asset_uid"),
                columns_by_name={"observation_time": "timestamptz", "asset_uid": "uuid"},
            ),
        )
    )
    detail = session.get(TimeIndexTable, table.uid)
    assert table.kind == "time_index"
    assert detail.index_names == ["observation_time", "asset_uid"]
    assert detail.storage_layout["uniqueness"]["columns"] == ["observation_time", "asset_uid"]


def test_update_dependencies_are_environment_scoped_and_acyclic(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    catalog = CatalogRepository(session)
    updates = UpdateRepository(session)

    def create_update(name, environment):
        table = catalog.register_table(
            registration(
                organization_uid=organization_uid,
                environment_uid=environment,
                data_source_uid=source_uid,
                physical_table_name=name,
                time_index=TimeIndexSpec(
                    time_index_name="observation_time",
                    index_names=("observation_time",),
                    columns_by_name={"observation_time": "timestamptz"},
                ),
            )
        )
        return updates.register_update(
            output_table_uid=table.uid,
            update_hash=f"hash_{name}",
            build_configuration={"name": name},
        )

    first = create_update("first", environment_uid)
    second = create_update("second", environment_uid)
    third = create_update("third", environment_uid)
    outside = create_update("outside", uuid4())
    assert session.get(UpdateDetails, first.uid) is not None

    updates.add_upstream_update(update_uid=second.uid, upstream_uid=first.uid)
    updates.add_upstream_update(update_uid=third.uid, upstream_uid=second.uid)
    updates.add_upstream_update(update_uid=third.uid, upstream_uid=second.uid)
    assert session.get(UpdateDependency, (third.uid, second.uid)) is not None

    with pytest.raises(CatalogInvariantError, match="acyclic"):
        updates.add_upstream_update(update_uid=first.uid, upstream_uid=third.uid)
    with pytest.raises(CatalogInvariantError, match="Environment"):
        updates.add_upstream_update(update_uid=first.uid, upstream_uid=outside.uid)
    with pytest.raises(CatalogInvariantError, match="Environment"):
        updates.add_upstream_table(update_uid=first.uid, table_uid=outside.output_table_uid)


def test_clearing_update_dependencies_resets_edges_and_cached_state(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    catalog = CatalogRepository(session)
    updates = UpdateRepository(session)

    def registered(name):
        return catalog.register_table(
            registration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=source_uid,
                physical_table_name=name,
                time_index=TimeIndexSpec(
                    time_index_name="observation_time",
                    index_names=("observation_time",),
                    columns_by_name={"observation_time": "timestamptz"},
                ),
            )
        )

    output = registered("clear_output")
    upstream = registered("clear_upstream")
    target = updates.register_update(
        output_table_uid=output.uid, update_hash="clear_target", build_configuration={}
    )
    source = updates.register_update(
        output_table_uid=upstream.uid, update_hash="clear_source", build_configuration={}
    )
    updates.add_upstream_update(update_uid=target.uid, upstream_uid=source.uid)
    updates.add_upstream_table(update_uid=target.uid, table_uid=upstream.uid)
    target.ogm_dependencies_linked = True
    target.all_dependencies_update_priority = [{"update_node_uid": str(source.uid)}]
    session.flush()

    result = updates.clear_dependencies(update_uid=target.uid)
    assert result == {
        "uid": str(target.uid),
        "cleared_update_dependency_count": 1,
        "cleared_table_dependency_count": 1,
        "ogm_dependencies_linked": False,
        "all_dependencies_update_priority": None,
    }
    assert session.get(UpdateDependency, (target.uid, source.uid)) is None
    assert session.get(UpdateTableDependency, (target.uid, upstream.uid)) is None
    assert not target.ogm_dependencies_linked
    assert target.all_dependencies_update_priority is None
    assert updates.clear_dependencies(update_uid=target.uid)[
        "cleared_update_dependency_count"
    ] == 0


def test_update_run_start_finish_and_result_are_catalog_owned(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    catalog = CatalogRepository(session)
    table = catalog.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            time_index=TimeIndexSpec(
                time_index_name="observation_time",
                index_names=("observation_time",),
                columns_by_name={"observation_time": "timestamptz"},
            ),
        )
    )
    updates = UpdateRepository(session)
    update_node = updates.register_update(
        output_table_uid=table.uid,
        update_hash="hash_run",
        build_configuration={},
    )
    actor_uid = uuid4()
    run = updates.start_execution(update_uid=update_node.uid, actor_user_uid=actor_uid)
    details = session.get(UpdateDetails, update_node.uid)
    assert run.trace_id
    assert run.updated_by_user_uid == actor_uid
    assert details.active_update is True
    assert details.active_update_status == "U"
    with pytest.raises(CatalogInvariantError, match="already active"):
        updates.start_execution(update_uid=update_node.uid)

    completed = updates.finish_execution(
        update_uid=update_node.uid, run_uid=run.uid, error_on_update=False
    )
    assert completed.ended_at is not None
    assert details.active_update is False
    assert details.active_update_status == "S"
    assert details.last_update == completed.ended_at
    assert (
        updates.finish_execution(
            update_uid=update_node.uid, run_uid=run.uid, error_on_update=False
        ).ended_at
        == completed.ended_at
    )
    with pytest.raises(CatalogInvariantError, match="result cannot change"):
        updates.finish_execution(update_uid=update_node.uid, run_uid=run.uid, error_on_update=True)

    error_run = updates.start_execution(update_uid=update_node.uid, trace_id="trace-error")
    updates.finish_execution(
        update_uid=update_node.uid, run_uid=error_run.uid, error_on_update=True
    )
    assert details.error_on_last_update is True
    assert details.active_update_status == "E"
    assert [item.uid for item in updates.list_runs(update_uid=update_node.uid, limit=1)] == [
        error_run.uid
    ]
    assert len(updates.list_runs(update_uid=update_node.uid, limit=999)) == 2
    details = updates.patch_details(update_uid=update_node.uid, values={"update_priority": 4})
    assert details.update_priority == 4
    assert details.last_update is not None
    with pytest.raises(CatalogInvariantError, match="Unknown update details fields"):
        updates.patch_details(update_uid=update_node.uid, values={"unrelated": True})


def test_update_run_cannot_finish_under_another_update(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    catalog = CatalogRepository(session)
    updates = UpdateRepository(session)
    nodes = []
    for name in ("first", "second"):
        table = catalog.register_table(
            registration(
                organization_uid=organization_uid,
                environment_uid=environment_uid,
                data_source_uid=source_uid,
                physical_table_name=name,
                time_index=TimeIndexSpec(
                    time_index_name="observation_time",
                    index_names=("observation_time",),
                    columns_by_name={"observation_time": "timestamptz"},
                ),
            )
        )
        nodes.append(
            updates.register_update(
                output_table_uid=table.uid,
                update_hash=f"hash_{name}",
                build_configuration={},
            )
        )
    run = updates.start_execution(update_uid=nodes[0].uid)
    with pytest.raises(CatalogInvariantError, match="does not belong"):
        updates.finish_execution(update_uid=nodes[1].uid, run_uid=run.uid, error_on_update=False)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"physical_table_name": "asset;DROP"}, "SQL identifier"),
        ({"physical_table_name": "Column 0"}, "SQL identifier"),
        ({"physical_table_name": "9first"}, "SQL identifier"),
        ({"physical_schema": "bad\x00schema"}, "physical_schema"),
        ({"physical_schema": 3}, "physical_schema must be a string"),
        ({"table_contract": ["invalid"]}, "table_contract must be an object"),
        ({"table_contract": {"physical": ["invalid"]}}, "table_contract.physical"),
    ],
)
def test_registration_rejects_unsafe_or_malformed_physical_identity(session, changes, message):
    repo = CatalogRepository(session)
    with pytest.raises(CatalogInvariantError, match=message):
        repo.register_table(
            registration(
                organization_uid=uuid4(),
                environment_uid=uuid4(),
                data_source_uid=uuid4(),
                **changes,
            )
        )
    assert session.query(MetaTable).count() == 0


def test_namespace_rename_and_deletion_preserve_assigned_table(session):
    organization_uid, environment_uid, source_uid = uuid4(), uuid4(), uuid4()
    repo = CatalogRepository(session)
    namespace, _ = repo.get_or_create_namespace(
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="Original",
    )
    table = repo.register_table(
        registration(
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            data_source_uid=source_uid,
            namespace_uid=namespace.uid,
        )
    )
    renamed = repo.rename_namespace(
        namespace_uid=namespace.uid,
        organization_uid=organization_uid,
        environment_uid=environment_uid,
        name="  New.Name  ",
    )
    assert renamed.name == "new.name"
    with pytest.raises(CatalogInvariantError, match="requested Environment"):
        repo.delete_namespace(
            namespace_uid=namespace.uid,
            organization_uid=organization_uid,
            environment_uid=uuid4(),
        )
    assert (
        repo.delete_namespace(
            namespace_uid=namespace.uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
        )
        == 1
    )
    session.refresh(table)
    assert table.namespace_uid is None
    assert session.get(MetaTable, table.uid) is not None
