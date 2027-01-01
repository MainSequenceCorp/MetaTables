"""The packaged initial revision creates the current schema on both databases."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from metatables.api.backend.persistence.database import (
    catalog_migration_connection,
    create_catalog_engine,
    migration_config,
    upgrade_catalog,
)
from metatables.api.backend.persistence.models import (
    Base,
    DataSource,
    Label,
    MetaTable,
    Namespace,
    PhysicalOperation,
)

INITIAL_REVISION = "0001_initial"
HEAD_REVISION = "0023_table_concepts"
VERSION_TABLE = "metatables_catalog_version"


@pytest.fixture(params=["sqlite", "postgresql"])
def empty_catalog(request, tmp_path):
    if request.param == "sqlite":
        engine = create_catalog_engine(
            f"sqlite:///{tmp_path / 'runtime.sqlite'}", allow_sqlite=True
        )
        try:
            yield engine
        finally:
            engine.dispose()
        return
    url = os.getenv("METATABLES_TEST_CATALOG_URL")
    if not url:
        pytest.skip("Temporary PostgreSQL catalog not configured")
    admin = create_catalog_engine(url)
    schema = "initial_" + uuid4().hex
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = sa.create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


@pytest.fixture
def catalog(empty_catalog):
    upgrade_catalog(empty_catalog)
    return empty_catalog


def test_catalog_history_has_one_initial_revision():
    script = ScriptDirectory.from_config(migration_config())
    revisions = list(script.walk_revisions())
    assert [revision.revision for revision in revisions] == [HEAD_REVISION, "0022_drop_table_search", "0021_owning_branch", "0020_run_trace_ids", "0019_invocation_node_runner", "0018_update_invocations", "0017_branch_principals", "0016_table_namespaces", "0015_namespace_creator", "0014_access_roles", "0013_security_check", "0012_table_creator", "0011_table_search", "0010_cascade_targets", "0009_timescale_policies", "0008_upload_receipts", "0007_external_relation_names", "0006_local_credentials", "0005_database_access", "0004_historical_run_graphs", "0003_run_log_capture", "0002_security_model", INITIAL_REVISION]
    for current, previous in zip(revisions, revisions[1:]):
        assert current.down_revision == previous.revision
    assert revisions[-1].down_revision is None
    assert script.get_bases() == [INITIAL_REVISION]
    assert script.get_heads() == [HEAD_REVISION]


def test_clean_install_migration_matches_catalog_metadata(catalog):
    with catalog.connect() as connection:
        context = MigrationContext.configure(
            connection,
            opts={
                "version_table": VERSION_TABLE,
                "compare_type": True,
                "include_object": lambda obj, name, kind, reflected, compared: name != "metatables_bootstrap_progress",
                "compare_server_default": True,
            },
        )
        assert context.get_current_heads() == (HEAD_REVISION,)
        assert compare_metadata(context, Base.metadata) == []
        inspector = sa.inspect(connection)
        assert set(inspector.get_table_names()) == set(Base.metadata.tables) | {VERSION_TABLE, "metatables_bootstrap_progress"}
        for name, table in Base.metadata.tables.items():
            assert {c["name"] for c in inspector.get_columns(name)} == set(table.c.keys())
            assert {item["name"] for item in inspector.get_check_constraints(name)} == {
                constraint.name
                for constraint in table.constraints
                if isinstance(constraint, sa.CheckConstraint)
            }
            # The baseline never creates platform tenancy fields or constraints.
            definitions = (
                inspector.get_columns(name)
                + inspector.get_indexes(name)
                + inspector.get_unique_constraints(name)
                + inspector.get_check_constraints(name)
            )
            assert all(
                "organization" not in str(item) and "environment" not in str(item)
                for item in definitions
            )
        if connection.dialect.name == "sqlite":
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_security_downgrade_requires_reviewed_backup(catalog):
    config = migration_config()
    with catalog_migration_connection(catalog) as connection:
        config.attributes["connection"] = connection
        with pytest.raises(RuntimeError, match="irreversible"):
            command.downgrade(config, "base")


def test_repeated_upgrade_preserves_registered_sources(catalog):
    uid, owner = uuid4(), uuid4()
    configuration = {"host": "db.example.test", "password_secret_uid": str(uuid4())}
    with catalog.begin() as connection:
        connection.execute(
            sa.insert(DataSource).values(
                uid=uid,
                created_by_user_uid=owner,
                display_name="Runtime",
                class_type="postgresql",
                configuration=configuration,
                is_runtime=True,
                is_default=True,
            )
        )
    upgrade_catalog(catalog)
    with catalog.connect() as connection:
        row = connection.execute(sa.select(DataSource.__table__)).mappings().one()
        assert row["uid"] == uid and row["created_by_user_uid"] == owner
        assert row["configuration"] == configuration and row["is_runtime"] and row["is_default"]


@pytest.mark.parametrize(
    "key",
    [
        "namespace",
        "identifier",
        "physical",
        "label_name",
        "label_slug",
        "idempotency",
        "default",
        "runtime",
    ],
)
def test_initial_schema_enforces_catalog_wide_uniqueness(catalog, key):
    source = uuid4()

    def insertion():
        if key == "namespace":
            return sa.insert(Namespace).values(name="shared")
        if key in {"identifier", "physical"}:
            return sa.insert(MetaTable).values(
                data_source_uid=source,
                identifier="shared" if key == "identifier" else None,
                physical_table_name="shared" if key == "physical" else uuid4().hex,
                kind="relational",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        if key.startswith("label_"):
            return sa.insert(Label).values(
                name="shared" if key == "label_name" else uuid4().hex,
                slug="shared" if key == "label_slug" else uuid4().hex,
            )
        if key == "idempotency":
            return sa.insert(PhysicalOperation).values(
                data_source_uid=source, operation_kind="create_table", idempotency_key="shared"
            )
        return sa.insert(DataSource).values(
            created_by_user_uid=uuid4(),
            display_name="Source",
            class_type="postgresql",
            configuration={},
            is_default=key == "default",
            is_runtime=key == "runtime",
        )

    with catalog.begin() as connection:
        connection.execute(insertion())
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(insertion())


def test_initial_schema_allows_empty_identifiers_and_supported_engines(catalog):
    with catalog.begin() as connection:
        for kind in ("sqlite", "postgresql", "timescale_db", "mysql", "mssql"):
            connection.execute(
                sa.insert(DataSource).values(
                    created_by_user_uid=uuid4(),
                    display_name=kind,
                    class_type=kind,
                    configuration={},
                )
            )
        for identifier in (None, None, "", ""):
            connection.execute(
                sa.insert(MetaTable).values(
                    data_source_uid=uuid4(),
                    identifier=identifier,
                    physical_table_name="shared",
                    kind="relational",
                    management_mode="external_registered",
                    schema_management_mode="external_registered",
                    provisioning_status="active",
                )
            )
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(
                sa.insert(DataSource).values(
                    created_by_user_uid=uuid4(),
                    display_name="Unsupported",
                    class_type="unsupported",
                    configuration={},
                )
            )


def test_initial_schema_enforces_foreign_keys_and_delete_actions(catalog):
    table, grant = Base.metadata.tables["meta_table"], Base.metadata.tables["meta_table_grant"]
    membership = Base.metadata.tables["meta_table_namespace"]
    namespace_uid, table_uid = uuid4(), uuid4()
    with catalog.begin() as connection:
        connection.execute(sa.insert(Namespace).values(uid=namespace_uid, name="linked"))
        connection.execute(
            table.insert().values(
                uid=table_uid,
                data_source_uid=uuid4(),
                physical_table_name="linked",
                kind="relational",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        connection.execute(membership.insert().values(
            meta_table_uid=table_uid, namespace_uid=namespace_uid, source="declared"))
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(membership.insert().values(
                meta_table_uid=table_uid, namespace_uid=uuid4(), source="declared"))
        connection.execute(
            grant.insert().values(
                meta_table_uid=table_uid, principal_kind="user", principal_uid=uuid4(), access_level="data_viewer"
            )
        )
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            connection.execute(
                grant.insert().values(
                    meta_table_uid=uuid4(), principal_kind="user", principal_uid=uuid4()
                )
            )
        # Deleting a namespace removes its memberships and keeps the table (ADR 0028).
        connection.execute(sa.delete(Namespace).where(Namespace.uid == namespace_uid))
        assert connection.scalar(sa.select(sa.func.count()).select_from(membership)) == 0
        assert connection.scalar(sa.select(table.c.uid).where(table.c.uid == table_uid)) == table_uid
        connection.execute(table.delete().where(table.c.uid == table_uid))
        assert connection.scalar(sa.select(sa.func.count()).select_from(grant)) == 0


def test_catalog_uses_the_declared_postgresql_driver_without_connecting():
    engine = create_catalog_engine("postgresql://postgres@127.0.0.1/metatables_test_catalog")
    try:
        assert engine.dialect.driver == "psycopg2"
    finally:
        engine.dispose()


def test_populated_security_upgrade_preserves_direct_grants_and_retires_copies(empty_catalog):
    from datetime import datetime, timezone

    from sqlalchemy.orm import Session

    from metatables.api.backend.domain.permission_rules import TrustedActorFacts
    from metatables.api.backend.persistence.grants import GrantRepository
    from metatables.api.backend.persistence.models import (
        GrantAudit,
        MetaTableGrant,
        MetaTableNamespace,
    )

    engine = empty_catalog
    config = migration_config()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, INITIAL_REVISION)
    writer, copy_only, live_reader, team_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        # A Core insert names only the columns of the revision under test.
        table_uid, namespace_uid = uuid4(), uuid4()
        session.execute(sa.insert(Namespace).values(uid=namespace_uid, name='research'))
        session.execute(sa.insert(MetaTable).values(
            uid=table_uid, data_source_uid=uuid4(),
            physical_table_name='legacy', kind='relational',
            management_mode='external_registered', schema_management_mode='external_registered',
            provisioning_status='active'))
        # Until 0016 a table had one namespace, in a column of its own row.
        linked = sa.table('meta_table', sa.column('uid', sa.Uuid()), sa.column('namespace_uid', sa.Uuid()))
        session.execute(linked.update().where(linked.c.uid == table_uid).values(namespace_uid=namespace_uid))
        session.commit()
    def legacy(name, **extra):
        columns = [sa.column(k, sa.Uuid()) for k in ('uid', 'principal_uid', *extra)]
        return sa.table(name, *columns, sa.column('principal_kind', sa.String()),
                        sa.column('can_view', sa.Boolean()), sa.column('can_edit', sa.Boolean()),
                        sa.column('created_at', sa.DateTime(timezone=True)))
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with engine.begin() as connection:
        connection.execute(legacy('meta_table_grant', meta_table_uid=None).insert().values(
            uid=uuid4(), meta_table_uid=table_uid, principal_kind='user', principal_uid=writer,
            can_view=True, can_edit=True, created_at=at))
        connection.execute(legacy('namespace_grant', namespace_uid=None).insert().values(
            uid=uuid4(), namespace_uid=namespace_uid, principal_kind='user', principal_uid=live_reader,
            can_view=True, can_edit=False, created_at=at))
        connection.execute(legacy('meta_table_inherited_grant', meta_table_uid=None, source_namespace_uid=None).insert().values(
            uid=uuid4(), meta_table_uid=table_uid, source_namespace_uid=uuid4(),
            principal_kind='user', principal_uid=copy_only, can_view=True, can_edit=True, created_at=at))
        team = sa.table('application_team', sa.column('uid', sa.Uuid()), sa.column('is_active', sa.Boolean()))
        connection.execute(team.insert().values(uid=team_uid, is_active=True))
    upgrade_catalog(engine)
    with Session(engine) as session:
        grants = GrantRepository(session)
        assert grants.may_access_table(table_uid=table_uid, actor=TrustedActorFacts(writer, True, frozenset()),
                                       action="tables.set_access")
        assert grants.may_access_table(table_uid=table_uid, actor=TrustedActorFacts(live_reader, True, frozenset()))
        assert not grants.may_access_table(table_uid=table_uid, actor=TrustedActorFacts(copy_only, True, frozenset()))
        direct = session.scalar(sa.select(MetaTableGrant))
        assert direct.principal_uid == writer and direct.access_level == 'owner'  # Writer becomes owner (0014).
        event = session.scalar(sa.select(GrantAudit))
        assert (event.principal_uid, event.previous_access, event.new_access, event.reason) == (copy_only, 'writer', None, 'retired_namespace_copy')
        assert 'application_team' not in sa.inspect(session.connection()).get_table_names()
        # 0016 turns the table's one namespace into a declared membership and drops the column.
        memberships = session.execute(sa.select(
            MetaTableNamespace.meta_table_uid, MetaTableNamespace.namespace_uid, MetaTableNamespace.source)).all()
        assert memberships == [(table_uid, namespace_uid, 'declared')]
        assert 'namespace_uid' not in {c['name'] for c in sa.inspect(session.connection()).get_columns('meta_table')}


def test_table_creator_upgrade_attributes_the_first_self_grant(empty_catalog):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy.orm import Session

    from metatables.api.backend.persistence.models import GrantAudit

    engine = empty_catalog
    config = migration_config()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0011_table_search")
    creator, sharer, admin = uuid4(), uuid4(), uuid4()
    attributed, granted_by_admin = uuid4(), uuid4()
    at = datetime(2026, 10, 3, tzinfo=timezone.utc)
    with Session(engine) as session:
        for uid, name in ((attributed, "attributed"), (granted_by_admin, "granted")):
            session.execute(sa.insert(MetaTable).values(
                uid=uid, data_source_uid=uuid4(), physical_table_name=name, kind="relational",
                management_mode="external_registered", schema_management_mode="external_registered",
                provisioning_status="active"))

        def audit(target, principal, actor, previous, new, when):
            session.add(GrantAudit(target_kind="table", target_uid=target, principal_kind="user",
                                   principal_uid=principal, previous_access=previous, new_access=new,
                                   actor_user_uid=actor, created_at=when))

        audit(attributed, sharer, sharer, None, "writer", at + timedelta(days=1))
        audit(attributed, creator, creator, None, "writer", at)
        audit(granted_by_admin, sharer, admin, None, "writer", at)
        session.commit()
    upgrade_catalog(engine)
    with Session(engine) as session:
        creators = dict(session.execute(sa.select(MetaTable.uid, MetaTable.created_by_user_uid)).all())
    assert creators == {attributed: creator, granted_by_admin: None}


def test_namespace_creator_upgrade_leaves_existing_namespaces_to_their_owners(empty_catalog):
    """Existing namespaces have no creating workload; the downgrade drops the column."""
    engine = empty_catalog
    config = migration_config()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0014_access_roles")
    existing = uuid4()
    with engine.begin() as connection:
        connection.execute(sa.insert(Namespace).values(uid=existing, name="research"))
    upgrade_catalog(engine)
    with engine.connect() as connection:
        assert connection.execute(sa.select(Namespace.created_by_workload_uid)).scalars().all() == [None]
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "0014_access_roles")
    assert "created_by_workload_uid" not in {c["name"] for c in sa.inspect(engine).get_columns("namespace")}


def test_update_invocations_upgrade_converts_saved_graphs_and_downgrade_restores_them(empty_catalog):
    """Each saved graph becomes one invocation with one head, under its root run's uid (ADR 0031)."""
    from datetime import datetime, timezone

    from metatables.api.backend.persistence.models import (
        TimeIndexTable,
        UpdateInvocation,
        UpdateInvocationHead,
        UpdateNode,
        UpdateRun,
    )

    engine = empty_catalog
    config = migration_config()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0017_branch_principals")
    # Core tables that name only the columns of the revision under test.
    old_run = sa.table(
        "update_run", sa.column("uid", sa.Uuid()), sa.column("update_uid", sa.Uuid()),
        sa.column("started_at", sa.DateTime(timezone=True)), sa.column("ended_at", sa.DateTime(timezone=True)),
        sa.column("error_on_update", sa.Boolean()), sa.column("trace_id", sa.String()),
        sa.column("updated_by_user_uid", sa.Uuid()), sa.column("log_capture", sa.JSON()),
        sa.column("root_run_uid", sa.Uuid()))
    old_graph = sa.table(
        "update_run_graph", sa.column("root_run_uid", sa.Uuid()), sa.column("snapshot", sa.JSON()),
        sa.column("node_states", sa.JSON()))
    source, table, job = uuid4(), uuid4(), uuid4()
    updates = {"root": uuid4(), "dependency": uuid4()}
    root, dependency, orphan = uuid4(), uuid4(), uuid4()
    started = datetime(2026, 11, 1, tzinfo=timezone.utc)
    snapshot = {"version": 1, "root_id": f"update:{updates['root']}", "nodes": [], "edges": [],
                "options": {"update_tree": True, "update_only_tree": False}}
    states = {f"update:{updates['root']}": {"state": "succeeded", "run_uid": str(root)}}
    with engine.begin() as connection:
        connection.execute(sa.insert(DataSource).values(
            uid=source, created_by_user_uid=uuid4(), display_name="Source", class_type="postgresql",
            configuration={}))
        connection.execute(sa.insert(MetaTable).values(
            uid=table, data_source_uid=source, kind="time_index", physical_table_name="t",
            management_mode="external_registered", schema_management_mode="external_registered",
            provisioning_status="active"))
        connection.execute(sa.insert(TimeIndexTable).values(
            meta_table_uid=table, time_index_name="time", index_names=["time"], storage_layout={}))
        for name, uid in updates.items():
            connection.execute(sa.insert(UpdateNode).values(
                uid=uid, output_table_uid=table, update_hash=name, build_configuration={}))
        blank = {"ended_at": None, "trace_id": None, "updated_by_user_uid": None, "log_capture": None,
                 "started_at": started, "error_on_update": False}
        connection.execute(sa.insert(old_run), [
            {**blank, "uid": root, "update_uid": updates["root"], "ended_at": started,
             "error_on_update": True, "trace_id": "trace", "updated_by_user_uid": source,
             "log_capture": {"job_run_uid": str(job)}, "root_run_uid": root},
            {**blank, "uid": dependency, "update_uid": updates["dependency"], "root_run_uid": root},
            # Its root run and graph were deleted: nothing is left for it to point at.
            {**blank, "uid": orphan, "update_uid": updates["dependency"], "root_run_uid": uuid4()},
        ])
        connection.execute(sa.insert(old_graph).values(root_run_uid=root, snapshot=snapshot, node_states=states))
    upgrade_catalog(engine)
    with engine.connect() as connection:
        saved = connection.execute(sa.select(UpdateInvocation)).one()
        assert (saved.uid, saved.failed, saved.execution_uid, saved.started_by_user_uid, saved.job_run_uid) == (
            root, True, "trace", source, job)
        # 0020 renames the execution UUID and adds the platform trace, which history lacks.
        assert saved.trace_id is None
        assert dict(connection.execute(sa.select(UpdateRun.uid, UpdateRun.execution_uid)).all())[root] == "trace"
        assert connection.execute(sa.select(UpdateRun.trace_id).distinct()).scalars().all() == [None]
        assert saved.ended_at is not None and saved.node_states == states
        assert saved.snapshot == {**{k: v for k, v in snapshot.items() if k != "root_id"},
                                  "version": 2, "head_ids": [f"update:{updates['root']}"]}
        assert connection.execute(sa.select(UpdateInvocationHead)).all() == [(root, updates["root"])]
        assert dict(connection.execute(sa.select(UpdateRun.uid, UpdateRun.invocation_uid)).all()) == {
            root: root, dependency: root, orphan: None}
    assert "update_run_graph" not in sa.inspect(engine).get_table_names()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "0017_branch_principals")
    with engine.connect() as connection:
        graph = connection.execute(sa.select(old_graph)).one()
        assert (graph.root_run_uid, graph.snapshot, graph.node_states) == (root, snapshot, states)
        assert dict(connection.execute(sa.select(old_run.c.uid, old_run.c.root_run_uid)).all()) == {
            root: root, dependency: root, orphan: None}
    assert "update_invocation" not in sa.inspect(engine).get_table_names()
