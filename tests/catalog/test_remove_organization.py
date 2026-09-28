"""Upgrade populated catalogs without losing references or merging ambiguous keys."""

import os
from datetime import datetime, timezone
from importlib.resources import files
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from api.backend.persistence.database import (
    catalog_migration_connection,
    create_catalog_engine,
    upgrade_catalog,
)
from api.backend.persistence.models import Base

OLD_REVISION = "0009_execution_run_identity"


def migrate(engine, target):
    config = Config()
    config.set_main_option("script_location", str(files("api.backend.migrations")))
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, target)


@pytest.fixture(params=["sqlite", "postgresql"])
def old_catalog(request, tmp_path):
    if request.param == "sqlite":
        engine = create_catalog_engine(
            f"sqlite:///{tmp_path / 'catalog.sqlite'}", allow_sqlite=True
        )
        migrate(engine, OLD_REVISION)
        yield engine
        engine.dispose()
        return
    url = os.getenv("METATABLES_TEST_CATALOG_URL")
    if not url:
        pytest.skip("Temporary PostgreSQL catalog not configured")
    admin = create_catalog_engine(url)
    schema = "migration_" + uuid4().hex
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = sa.create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        migrate(engine, OLD_REVISION)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def insert_old(connection, table_name, *, organization_uid=None, **values):
    """Use current application defaults, plus the historical required column."""
    current = Base.metadata.tables.get(table_name)
    if current is None:
        current = sa.Table(table_name, sa.MetaData(),
            sa.Column("environment_uid", sa.Uuid()),
            sa.Column("updated_at", sa.DateTime(), default=lambda: datetime.now(timezone.utc)))
    for column in current.c:
        if column.name not in values and column.default is not None:
            default = column.default
            values[column.name] = default.arg(None) if default.is_callable else default.arg
    table = sa.Table(table_name, sa.MetaData(), autoload_with=connection)
    # SQLite reflects UUID as CHAR; restore the public UUID bind processor.
    for column in current.c:
        if isinstance(column.type, sa.Uuid):
            table.c[column.name].type = sa.Uuid()
    if "environment_uid" in table.c:
        table.c.environment_uid.type = sa.Uuid()
    if "organization_uid" in table.c:
        table.c.organization_uid.type = sa.Uuid()
        values["organization_uid"] = organization_uid or uuid4()
    connection.execute(table.insert().values(**values))
    return values


def seed_catalog(engine, *, environment_uid=None, data_source_uid=None):
    env, source, organization, user = (
        environment_uid or uuid4(),
        data_source_uid or uuid4(),
        uuid4(),
        uuid4(),
    )
    with engine.begin() as connection:
        ns = insert_old(
            connection, "namespace", organization_uid=organization, environment_uid=env, name="app"
        )
        table = insert_old(
            connection,
            "meta_table",
            organization_uid=organization,
            environment_uid=env,
            data_source_uid=source,
            namespace_uid=ns["uid"],
            physical_table_name="prices",
            physical_schema="public",
            kind="time_index",
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
        )
        insert_old(
            connection,
            "meta_table_grant",
            meta_table_uid=table["uid"],
            principal_kind="user",
            principal_uid=user,
            can_edit=True,
        )
        label = insert_old(
            connection, "label", organization_uid=organization, name="Prices", slug="prices"
        )
        insert_old(
            connection, "meta_table_label", meta_table_uid=table["uid"], label_uid=label["uid"]
        )
        insert_old(
            connection,
            "time_index_table",
            meta_table_uid=table["uid"],
            time_index_name="time",
            index_names=["time"],
            storage_layout={},
        )
        updater = insert_old(
            connection,
            "update_node",
            organization_uid=organization,
            environment_uid=env,
            output_table_uid=table["uid"],
            update_hash="prices",
        )
        insert_old(connection, "update_details", update_uid=updater["uid"])
        insert_old(
            connection,
            "physical_operation",
            organization_uid=organization,
            environment_uid=env,
            data_source_uid=source,
            meta_table_uid=table["uid"],
            operation_kind="create_table",
            idempotency_key="create",
        )
        insert_old(
            connection,
            "environment_policy",
            organization_uid=organization,
            environment_uid=env,
            protect_meta_tables_from_deletion=True,
        )
        team = insert_old(
            connection, "application_team", organization_uid=organization, uid=uuid4()
        )
        insert_old(connection, "application_team_member", team_uid=team["uid"], user_uid=user)
    return table


def test_upgrade_preserves_rows_links_and_current_constraints(old_catalog):
    table = seed_catalog(old_catalog)
    with old_catalog.connect() as connection:
        before = {
            name: connection.scalar(
                sa.select(sa.func.count()).select_from(
                    sa.Table(name, sa.MetaData(), autoload_with=connection)
                )
            )
            for name in Base.metadata.tables
            if name in sa.inspect(connection).get_table_names()
        }
    upgrade_catalog(old_catalog)
    inspector = sa.inspect(old_catalog)
    assert "organization_member" not in inspector.get_table_names()
    with old_catalog.connect() as connection:
        inspector = sa.inspect(connection)
        for name, model in Base.metadata.tables.items():
            assert {c["name"] for c in inspector.get_columns(name)} == set(model.c.keys())
            assert all(
                "organization" not in str(item)
                for item in inspector.get_indexes(name) + inspector.get_unique_constraints(name)
            )
            assert connection.scalar(sa.select(sa.func.count()).select_from(model)) == before.get(name, 0)
        assert (
            connection.scalar(sa.select(Base.metadata.tables["meta_table"].c.namespace_uid))
            == table["namespace_uid"]
        )
        if connection.dialect.name == "sqlite":
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


@pytest.mark.parametrize(
    "collision", ["meta_table", "physical_operation", "label_name", "label_slug"]
)
def test_collision_fails_before_any_schema_change(old_catalog, collision):
    table = seed_catalog(old_catalog)
    with old_catalog.begin() as connection:
        if collision == "meta_table":
            values = {k: v for k, v in table.items() if k not in {"uid", "organization_uid"}}
            insert_old(connection, "meta_table", **values)
        elif collision == "physical_operation":
            insert_old(
                connection,
                "physical_operation",
                environment_uid=table["environment_uid"],
                data_source_uid=table["data_source_uid"],
                operation_kind="drop_table",
                idempotency_key="create",
            )
        else:
            insert_old(
                connection,
                "label",
                name="Prices" if collision == "label_name" else "Other",
                slug="prices" if collision == "label_slug" else "other",
            )
    with pytest.raises(RuntimeError, match="Resolve duplicate"):
        upgrade_catalog(old_catalog)
    inspector = sa.inspect(old_catalog)
    assert "organization_member" in inspector.get_table_names()
    assert "organization_uid" in {c["name"] for c in inspector.get_columns("environment_policy")}
    with old_catalog.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            == OLD_REVISION
        )
        if connection.dialect.name == "sqlite":
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def legacy_workspace(tmp_path):
    import json
    import sqlite3
    from uuid import NAMESPACE_URL, uuid5

    from mainsequence.code_repository_context import GitCodeRepositorySourceContext

    from api.backend.integrations.local_workspace import _bind_file

    source = GitCodeRepositorySourceContext(
        tmp_path / "checkout", "example.test/repo", "test", "refs/heads/test", "a" * 40
    )
    root, partition = tmp_path / "stores", uuid4()
    identity = json.dumps(
        [
            str(partition),
            str(source.repository_root.resolve()),
            source.canonical_repository_identity,
            source.repository_branch,
        ],
        separators=(",", ":"),
    )
    old_uid = uuid5(NAMESPACE_URL, "metatables:workspace:" + identity)
    directory = root / str(partition) / str(old_uid)
    directory.mkdir(parents=True)
    for purpose in ("catalog", "tables"):
        _bind_file(directory / f"{purpose}.sqlite", workspace_uid=old_uid, purpose=purpose)
    engine = create_catalog_engine(f"sqlite:///{directory / 'catalog.sqlite'}", allow_sqlite=True)
    migrate(engine, OLD_REVISION)
    seed = seed_catalog(engine, environment_uid=old_uid, data_source_uid=uuid5(old_uid, "tables"))
    engine.dispose()
    with sqlite3.connect(directory / "tables.sqlite") as connection:
        connection.execute("CREATE TABLE prices (value INTEGER)")
        connection.execute("INSERT INTO prices VALUES (42)")
        connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
        connection.execute("INSERT INTO alembic_version VALUES ('application_revision')")
    return directory, source, {"METATABLES_LOCAL_STORAGE_DIR": str(root)}, seed


def test_cli_adoption_preserves_catalog_and_physical_data(tmp_path, monkeypatch):
    import hashlib
    import sqlite3

    from mainsequence import code_repository_context
    from typer.testing import CliRunner

    from api.backend.integrations.local_workspace import select_local_workspace
    from metatables.cli.app import app

    directory, source, values, seed = legacy_workspace(tmp_path)
    originals = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.iterdir()
        if path.is_file()
    }
    with pytest.raises(RuntimeError, match="earlier local store"):
        select_local_workspace(source=source, values=values)
    monkeypatch.setattr(code_repository_context, "get_git_source_context", lambda: source)
    monkeypatch.setenv("METATABLES_LOCAL_STORAGE_DIR", values["METATABLES_LOCAL_STORAGE_DIR"])
    for name in (
        "METATABLES_CATALOG_DATABASE_URL",
        "METATABLES_LOCAL_TABLES_FILE",
        "METATABLES_DATA_SOURCE_UID",
    ):
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(app, ["local-storage", "adopt", str(directory)])
    assert result.exit_code == 0, result.output
    workspace = select_local_workspace(source=source, values=values)
    assert workspace.catalog_path.parent.parent == tmp_path / "stores"
    assert workspace.uid != seed["environment_uid"]
    engine = create_catalog_engine(workspace.catalog_url, allow_sqlite=True)
    with engine.connect() as connection:
        table = connection.execute(sa.select(Base.metadata.tables["meta_table"])).mappings().one()
        assert table["uid"] == seed["uid"]
        assert "environment_uid" not in table
        assert table["data_source_uid"] == workspace.data_source.uid
        assert (
            connection.scalar(
                sa.select(sa.func.count()).select_from(Base.metadata.tables["meta_table_grant"])
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(
                    Base.metadata.tables["meta_table"].c.protect_from_deletion
                )
            )
            is True
        )
    engine.dispose()
    with sqlite3.connect(workspace.tables_path) as connection:
        assert connection.execute("SELECT value FROM prices").fetchall() == [(42,)]
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "application_revision",
        )
    assert all(
        hashlib.sha256(path.read_bytes()).hexdigest() == digest
        for path, digest in originals.items()
    )
    again = CliRunner().invoke(app, ["local-storage", "adopt", str(directory)])
    assert again.exit_code != 0 and "already exists" in again.output


def test_failed_adoption_keeps_originals_and_removes_partial_destination(tmp_path):
    from api.backend.integrations.local_storage_adoption import adopt_local_storage
    from api.backend.integrations.local_workspace import select_local_workspace

    directory, source, values, _seed = legacy_workspace(tmp_path)
    engine = create_catalog_engine(f"sqlite:///{directory / 'catalog.sqlite'}", allow_sqlite=True)
    with engine.begin() as connection:
        insert_old(connection, "label", name="Prices", slug="other")
    engine.dispose()
    target = select_local_workspace(source=source, values=values, bind_files=False)
    with pytest.raises(RuntimeError, match="Resolve duplicate"):
        adopt_local_storage(directory, source=source, values=values)
    assert directory.is_dir()
    assert not target.catalog_path.parent.exists()
    assert not list(target.catalog_path.parent.parent.glob(".adopt-*"))


@pytest.mark.parametrize('collision', ['namespace', 'identifier', 'idempotency'])
def test_environment_removal_checks_collisions_before_protection_or_schema_changes(old_catalog, collision):
    seed = seed_catalog(old_catalog)
    migrate(old_catalog, '0010_remove_organization')
    with old_catalog.begin() as connection:
        if collision == 'namespace':
            insert_old(connection, 'namespace', environment_uid=uuid4(), name='app')
        elif collision == 'identifier':
            table = sa.Table('meta_table', sa.MetaData(), autoload_with=connection)
            connection.execute(table.update().values(identifier='shared'))
            values = {key: value for key, value in seed.items() if key not in {'uid', 'organization_uid'}}
            values.update(environment_uid=uuid4(), physical_table_name='other_prices', identifier='shared')
            insert_old(connection, 'meta_table', **values)
        else:
            insert_old(connection, 'physical_operation', environment_uid=uuid4(),
                       data_source_uid=seed['data_source_uid'], operation_kind='drop_table',
                       idempotency_key='create')
    with pytest.raises(RuntimeError, match='Resolve duplicate'):
        upgrade_catalog(old_catalog)
    with old_catalog.connect() as connection:
        assert connection.exec_driver_sql('SELECT version_num FROM alembic_version').scalar() == '0010_remove_organization'
        assert 'environment_policy' in sa.inspect(connection).get_table_names()
        assert 'environment_uid' in {c['name'] for c in sa.inspect(connection).get_columns('meta_table')}
        assert not connection.exec_driver_sql('SELECT protect_from_deletion FROM meta_table LIMIT 1').scalar()
        if connection.dialect.name == 'sqlite':
            assert connection.exec_driver_sql('PRAGMA foreign_keys').scalar() == 1


def test_environment_removal_preserves_effective_protection_and_allows_empty_identifiers(old_catalog):
    seed = seed_catalog(old_catalog)
    migrate(old_catalog, '0010_remove_organization')
    with old_catalog.begin() as connection:
        for identifier in (None, None, '', ''):
            values = {key: value for key, value in seed.items() if key not in {'uid', 'organization_uid'}}
            values.update(environment_uid=uuid4(), physical_table_name='prices_' + uuid4().hex,
                          identifier=identifier)
            insert_old(connection, 'meta_table', **values)
    upgrade_catalog(old_catalog)
    with old_catalog.connect() as connection:
        inspector = sa.inspect(connection)
        assert 'environment_policy' not in inspector.get_table_names()
        for name in Base.metadata.tables:
            assert all('environment' not in item['name'] for item in inspector.get_columns(name))
            assert all('environment' not in str(item) for item in inspector.get_indexes(name) + inspector.get_unique_constraints(name))
        table = Base.metadata.tables['meta_table']
        rows = connection.execute(sa.select(table.c.uid, table.c.protect_from_deletion)).all()
        assert len(rows) == 5
        assert dict(rows)[seed['uid']] is True
        assert sum(bool(protected) for uid, protected in rows) == 1
        assert connection.scalar(sa.select(sa.func.count()).select_from(Base.metadata.tables['meta_table_grant'])) == 1
        if connection.dialect.name == 'sqlite':
            assert connection.exec_driver_sql('PRAGMA foreign_key_check').all() == []


def test_current_catalog_rejects_duplicate_nonempty_identifiers_and_names(old_catalog):
    seed = seed_catalog(old_catalog)
    upgrade_catalog(old_catalog)
    with old_catalog.begin() as connection:
        table = Base.metadata.tables['meta_table']
        connection.execute(table.update().values(identifier='unique_name'))
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            insert_old(connection, 'namespace', name='app')
        values = {key: value for key, value in seed.items()
                  if key not in {'uid', 'organization_uid', 'environment_uid'}}
        values.update(physical_table_name='new_physical_name', identifier='unique_name')
        with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
            insert_old(connection, 'meta_table', **values)
